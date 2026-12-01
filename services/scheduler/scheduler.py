"""Scheduler and process supervisor (README §32). Schedule: services/scheduler/jobs.py.

    .venv/bin/python -m services.scheduler.scheduler status          # jobs, services, token
    .venv/bin/python -m services.scheduler.scheduler run-job eod_pipeline
    .venv/bin/python -m services.scheduler.scheduler run             # the long-running scheduler

Every job run is recorded in sync_run as job 'sched:<name>' (so restarts never repeat
a finished job). Failures, skips (no Kite token) and service crashes raise CRITICAL
risk events, which the Telegram dispatcher sends. Logs: logs/scheduler/.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import threading
import time as _time
from datetime import date, datetime, timezone
from pathlib import Path

from services.alerts.outbox import enqueue_text
from services.scheduler.jobs import (
    IST, JOBS, SERVICES, Backoff, Job, Service, job_due, service_should_run, token_reminder_due,
)
from shared.utils.settings import ROOT

LOG_DIR = ROOT / "logs" / "scheduler"
TICK_SECONDS = 20
STABLE_AFTER_S = 300


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def kite_token_ok() -> bool:
    try:
        from shared.broker.kite_auth import TokenStore  # noqa: PLC0415
        from shared.utils.settings import load_env  # noqa: PLC0415
        load_env()
        key = os.environ.get("KITE_API_KEY", "")
        return bool(key) and key != "replace_me" and TokenStore(key).load_valid() is not None
    except Exception:  # noqa: BLE001
        return False


def run_command(cmd: tuple[str, ...], log_path: Path, timeout_s: int) -> int:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    with log_path.open("a") as fh:
        fh.write(f"\n$ {' '.join(cmd)}  [{utcnow():%Y-%m-%d %H:%M:%S} UTC]\n")
        fh.flush()
        try:
            return subprocess.run(cmd, cwd=ROOT, stdout=fh, stderr=subprocess.STDOUT, timeout=timeout_s).returncode
        except subprocess.TimeoutExpired:
            fh.write(f"TIMEOUT after {timeout_s}s\n")
            return 124


def spawn_process(cmd: tuple[str, ...], log_path: Path):
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    fh = log_path.open("a")
    fh.write(f"\n=== start {' '.join(cmd)}  [{utcnow():%Y-%m-%d %H:%M:%S} UTC]\n")
    fh.flush()
    return subprocess.Popen(cmd, cwd=ROOT, stdout=fh, stderr=subprocess.STDOUT, start_new_session=True)


class Scheduler:
    def __init__(self, conn, *, runner=run_command, spawner=spawn_process, token_ok=kite_token_ok,
                 clock=utcnow, jobs=JOBS, services=SERVICES, background=True) -> None:
        self.conn, self.runner, self.spawner, self.token_ok, self.clock = conn, runner, spawner, token_ok, clock
        self.jobs, self.services, self.background = jobs, services, background
        self.procs: dict[str, tuple] = {}            # name -> (process, started_at)
        self.backoff: dict[str, Backoff] = {s.name: Backoff() for s in services}
        self.skip_alerted: set[tuple[str, date]] = set()
        self.last_token_reminder: datetime | None = None
        self.worker: threading.Thread | None = None
        self.lock = threading.Lock()

    # ----------------------------------------------------------------- records
    def _q(self, sql, params=()):
        with self.lock, self.conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall() if cur.description else []

    def _critical(self, code: str, message: str) -> None:
        self._q("INSERT INTO risk_event (severity, rule_code, message, context) VALUES ('CRITICAL', %s, %s, '{}')",
                (code, message))

    def last_success(self, job: Job) -> date | None:
        # The scheduled day is stored explicitly, so "done today" follows the scheduler's own clock.
        row = self._q("SELECT max((stats->>'day')::date) FROM sync_run WHERE job = %s AND status = 'SUCCESS'",
                      (f"sched:{job.name}",))
        return row[0][0] if row else None

    # -------------------------------------------------------------------- jobs
    def run_job(self, job: Job, now: datetime | None = None) -> str:
        now = now or self.clock()
        today = now.astimezone(IST).date()
        if job.needs_token and not self.token_ok():
            if (job.name, today) not in self.skip_alerted:
                self.skip_alerted.add((job.name, today))
                self._critical("JOB_WAITING_FOR_KITE_LOGIN",
                               f"{job.name} is waiting: Kite token invalid. Run .venv/bin/python scripts/kite_login.py")
            return "WAITING"
        run_id = self._q("INSERT INTO sync_run (job, stats) VALUES (%s, %s) RETURNING id",
                         (f"sched:{job.name}", json.dumps({"day": str(today)})))[0][0]
        log = LOG_DIR / f"{job.name}-{today}.log"
        status, failed_step = "SUCCESS", None
        t0 = _time.monotonic()
        for step in job.steps:
            rc = self.runner(step, log, job.timeout_s)
            if rc != 0:
                status, failed_step = "FAILED", {"cmd": " ".join(step), "exit_code": rc}
                break
        stats = {"day": str(today), "seconds": round(_time.monotonic() - t0, 1), "log": str(log.relative_to(ROOT)),
                 "failed": failed_step}
        self._q("UPDATE sync_run SET finished_at = NOW(), status = %s, stats = %s WHERE id = %s",
                (status, json.dumps(stats), run_id))
        if status != "SUCCESS":
            self._critical("SCHEDULED_JOB_FAILED", f"{job.name} failed at `{failed_step['cmd']}` "
                                                   f"(exit {failed_step['exit_code']}); see {stats['log']}")
        return status

    def _start_job_async(self, job: Job, now: datetime) -> None:
        def work():
            try:
                self.run_job(job, now)
            except Exception as exc:  # noqa: BLE001
                self._critical("SCHEDULER_ERROR", f"{job.name}: {type(exc).__name__}: {str(exc)[:200]}")
        if self.background:
            self.worker = threading.Thread(target=work, name=f"job-{job.name}", daemon=True)
            self.worker.start()
        else:
            work()

    # ---------------------------------------------------------------- services
    def supervise(self, now: datetime) -> None:
        token = None
        for svc in self.services:
            should = service_should_run(svc, now)
            if should and svc.needs_token:
                token = self.token_ok() if token is None else token
                should = token
            running = self.procs.get(svc.name)
            if running:
                proc, started = running
                rc = proc.poll()
                if rc is not None:                       # it exited by itself
                    del self.procs[svc.name]
                    if should:
                        bo = self.backoff[svc.name]
                        delay = bo.crashed(now)
                        if bo.failures == 1 or bo.failures % 10 == 0:
                            self._critical("SERVICE_CRASHED", f"{svc.name} exited (code {rc}); restart in "
                                                              f"{delay:.0f}s (failure #{bo.failures})")
                    continue
                if not should:
                    self._stop(svc.name, proc)
                elif (now - started).total_seconds() > STABLE_AFTER_S:
                    self.backoff[svc.name].reset()
                continue
            if should and self.backoff[svc.name].may_start(now):
                self.procs[svc.name] = (self.spawner(svc.cmd, LOG_DIR / f"{svc.name}-{now.astimezone(IST).date()}.log"),
                                        now)

    def _stop(self, name: str, proc) -> None:
        try:
            proc.send_signal(signal.SIGINT)              # services treat Ctrl-C as a clean stop
            proc.wait(timeout=30)
        except Exception:  # noqa: BLE001
            proc.kill()
        self.procs.pop(name, None)

    def stop_all(self) -> None:
        for name, (proc, _) in list(self.procs.items()):
            self._stop(name, proc)

    # -------------------------------------------------------------------- tick
    def tick(self, now: datetime | None = None) -> dict:
        now = now or self.clock()
        if not self.token_ok() and token_reminder_due(now, self.last_token_reminder):
            self.last_token_reminder = now
            enqueue_text(self.conn, "reminder", f"kite_login:{now.astimezone(IST):%Y%m%d%H%M}",
                         "🔑 <b>Kite login needed</b> (the token expires at 06:00 IST).\n"
                         "<code>.venv/bin/python scripts/kite_login.py</code>\n"
                         "Waiting jobs and the paper runner start once you've logged in.")
        started = None
        if not (self.worker and self.worker.is_alive()):
            for job in self.jobs:
                if job_due(job, now, self.last_success(job)):
                    if job.needs_token and not self.token_ok():
                        self.run_job(job, now)           # records the wait (alerts once a day)
                        continue
                    self._start_job_async(job, now)
                    started = job.name
                    break                                # one job at a time
        self.supervise(now)
        detail = {"running_job": started or (self.worker.name if self.worker and self.worker.is_alive() else None),
                  "services": {n: p.pid for n, (p, _) in self.procs.items()}}
        self._q("INSERT INTO service_heartbeat (service, at, detail) VALUES ('scheduler', %s, %s) "
                "ON CONFLICT (service) DO UPDATE SET at = EXCLUDED.at, detail = EXCLUDED.detail",
                (now, json.dumps(detail)))
        return detail

    def run_forever(self) -> None:
        def _term(*_):
            raise KeyboardInterrupt
        signal.signal(signal.SIGTERM, _term)
        try:
            while True:
                try:
                    self.tick()
                except KeyboardInterrupt:
                    raise
                except Exception as exc:  # noqa: BLE001
                    self._critical("SCHEDULER_ERROR", f"{type(exc).__name__}: {str(exc)[:200]}")
                _time.sleep(TICK_SECONDS)
        finally:
            self.stop_all()


def status(conn) -> None:
    now = utcnow()
    print(f"Now {now.astimezone(IST):%a %d %b %H:%M} IST · Kite token: {'valid' if kite_token_ok() else 'INVALID'}")
    print("\nJobs:")
    with conn.cursor() as cur:
        for job in JOBS:
            cur.execute("""SELECT status, (started_at AT TIME ZONE 'Asia/Kolkata')::timestamp(0), stats FROM sync_run
                           WHERE job = %s ORDER BY id DESC LIMIT 1""", (f"sched:{job.name}",))
            row = cur.fetchone()
            last = f"{row[0]} at {row[1]}" if row else "never run"
            print(f"  {job.name:<17} {job.days:<9} {job.at:%H:%M} (catch-up until {job.catch_up_until:%H:%M})  last: {last}")
        print("\nServices (heartbeats):")
        cur.execute("SELECT service, (at AT TIME ZONE 'Asia/Kolkata')::timestamp(0), detail FROM service_heartbeat "
                    "ORDER BY service")
        beats = {s: (a, d) for s, a, d in cur.fetchall()}
    for svc in SERVICES:
        window = "always" if svc.start is None else f"{svc.days} {svc.start:%H:%M}-{svc.stop:%H:%M}"
        print(f"  {svc.name:<17} {window:<24} should run now: {service_should_run(svc, now)}")
    for s, (a, d) in beats.items():
        print(f"  heartbeat {s:<14} {a}  {json.dumps(d)[:120]}")


def main() -> int:
    ap = argparse.ArgumentParser(description="Scheduler")
    ap.add_argument("cmd", choices=["run", "status", "run-job"])
    ap.add_argument("job", nargs="?")
    args = ap.parse_args()
    import psycopg  # noqa: PLC0415
    from shared.utils.settings import database_url, load_env  # noqa: PLC0415
    load_env()
    with psycopg.connect(database_url(), autocommit=True) as conn:
        if args.cmd == "status":
            status(conn)
            return 0
        sched = Scheduler(conn, background=args.cmd == "run")
        if args.cmd == "run-job":
            job = next((j for j in JOBS if j.name == args.job), None)
            if job is None:
                print(f"Unknown job. Choose from: {', '.join(j.name for j in JOBS)}", file=sys.stderr)
                return 2
            result = sched.run_job(job)
            print(f"{job.name}: {result} (log: logs/scheduler/{job.name}-{utcnow().astimezone(IST).date()}.log)")
            return 0 if result == "SUCCESS" else 1
        from shared.utils.singleton import AlreadyRunning, acquire  # noqa: PLC0415
        try:
            acquire(conn, "scheduler")
        except AlreadyRunning as exc:
            print(f"Not starting: {exc}.", file=sys.stderr)
            return 3
        print("Scheduler running. Ctrl-C to stop (stops managed services too).")
        try:
            sched.run_forever()
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
