from datetime import date, datetime, time, timedelta

import pytest

from services.scheduler.jobs import IST, JOBS, SERVICES, Backoff, Job, job_due, service_should_run, token_reminder_due
from services.scheduler.scheduler import Scheduler
from tests.conftest import q


def at(y, m, d, hh, mm):
    return datetime(y, m, d, hh, mm, tzinfo=IST)


WED, FRI, SAT = (2026, 12, 2), (2026, 12, 4), (2026, 12, 5)
EOD = next(j for j in JOBS if j.name == "eod_pipeline")
WEEKLY = next(j for j in JOBS if j.name == "weekly_universe")
RUNNER = next(s for s in SERVICES if s.name == "paper_runner")
ALERTS = next(s for s in SERVICES if s.name == "telegram_alerts")


def test_job_due_windows_and_once_per_day():
    assert not job_due(EOD, at(*WED, 15, 0), None)              # too early
    assert job_due(EOD, at(*WED, 16, 5), None)
    assert job_due(EOD, at(*WED, 21, 0), None)                  # catch-up after sleeping
    assert not job_due(EOD, at(*WED, 23, 45), None)             # past catch-up
    assert not job_due(EOD, at(*WED, 17, 0), date(*WED))        # already done today
    assert job_due(EOD, at(*WED, 17, 0), date(2026, 12, 1))     # done yesterday only
    assert not job_due(EOD, at(*SAT, 17, 0), None)              # weekend
    assert not job_due(WEEKLY, at(*WED, 18, 30), None) and job_due(WEEKLY, at(*FRI, 18, 30), None)


def test_service_windows():
    assert service_should_run(ALERTS, at(*SAT, 3, 0))
    assert service_should_run(RUNNER, at(*WED, 9, 0)) and service_should_run(RUNNER, at(*WED, 15, 59))
    assert not service_should_run(RUNNER, at(*WED, 16, 0)) and not service_should_run(RUNNER, at(*SAT, 10, 0))


def test_token_reminder_cadence():
    assert not token_reminder_due(at(*WED, 8, 0), None)
    first = at(*WED, 8, 30)
    assert token_reminder_due(first, None)
    assert not token_reminder_due(first + timedelta(minutes=10), first)
    assert token_reminder_due(first + timedelta(minutes=30), first)
    assert not token_reminder_due(at(*SAT, 9, 0), None)


def test_backoff_doubles_and_caps():
    b, now = Backoff(), at(*WED, 9, 0)
    assert [b.crashed(now) for _ in range(8)] == [10, 20, 40, 80, 160, 320, 600, 600]
    assert not b.may_start(now + timedelta(seconds=599)) and b.may_start(now + timedelta(seconds=600))


class FakeRunner:
    def __init__(self, fail_on=None):
        self.cmds, self.fail_on = [], fail_on

    def __call__(self, cmd, log, timeout):
        self.cmds.append(cmd)
        return 1 if self.fail_on and self.fail_on in " ".join(cmd) else 0


class FakeProc:
    _pid = 1000

    def __init__(self, cmd):
        FakeProc._pid += 1
        self.pid, self.cmd, self.rc, self.signals = FakeProc._pid, cmd, None, []

    def poll(self):
        return self.rc

    def send_signal(self, s):
        self.signals.append(s)
        self.rc = 0

    def wait(self, timeout=None):
        return self.rc

    def kill(self):
        self.rc = -9


class Spawner:
    def __init__(self):
        self.procs = []

    def __call__(self, cmd, log):
        p = FakeProc(cmd)
        self.procs.append(p)
        return p


@pytest.fixture
def sched(test_db):
    test_db.autocommit = True
    token = {"ok": True}
    clock = [at(*WED, 16, 10)]
    runner, spawner = FakeRunner(), Spawner()
    s = Scheduler(test_db, runner=runner, spawner=spawner, token_ok=lambda: token["ok"],
                  clock=lambda: clock[0], background=False)
    return s, test_db, runner, spawner, token, clock


def test_eod_pipeline_runs_steps_in_order_once(sched):
    s, conn, runner, _, _, clock = sched
    s.tick(clock[0])
    assert [c[2] for c in runner.cmds] == ["services.backfill.backfill", "services.scanner.run_daily",
                                           "services.execution.cli"]
    assert q(conn, "SELECT status FROM sync_run WHERE job = 'sched:eod_pipeline'") == [("SUCCESS",)]
    s.tick(clock[0] + timedelta(minutes=5))                     # same day: not again (also after restart)
    s2 = Scheduler(conn, runner=runner, spawner=Spawner(), token_ok=lambda: True, background=False)
    s2.tick(clock[0] + timedelta(minutes=10))
    assert len(runner.cmds) == 3


def test_failed_step_stops_pipeline_and_alerts(sched):
    s, conn, _, _, _, clock = sched
    s.runner = FakeRunner(fail_on="services.scanner.run_daily")
    assert s.run_job(EOD, clock[0]) == "FAILED"
    assert [c[2] for c in s.runner.cmds] == ["services.backfill.backfill", "services.scanner.run_daily"]
    msg = q(conn, "SELECT message FROM risk_event WHERE rule_code = 'SCHEDULED_JOB_FAILED'")[0][0]
    assert "services.scanner.run_daily" in msg and "exit 1" in msg


def test_waits_for_kite_login_alerts_once_then_runs(sched):
    s, conn, runner, _, token, clock = sched
    token["ok"] = False
    s.tick(clock[0])
    s.tick(clock[0] + timedelta(minutes=1))
    assert runner.cmds == []
    assert q(conn, "SELECT count(*) FROM risk_event WHERE rule_code = 'JOB_WAITING_FOR_KITE_LOGIN'") == [(1,)]
    token["ok"] = True
    s.tick(clock[0] + timedelta(minutes=2))
    assert len(runner.cmds) == 3


def test_supervisor_windows_crash_backoff_and_stop(sched):
    s, conn, _, spawner, token, _ = sched
    s.jobs = ()                                                 # only services in this test
    morning = at(*WED, 9, 5)
    s.tick(morning)
    names = sorted(p.cmd[2] for p in spawner.procs)
    assert names == ["services.alerts.telegram", "services.commodities.watcher", "services.execution.paper_runner",
                     "services.intraday.in_play", "services.news.watcher", "services.options.strategy_paper",
                     "services.us.daily", "services.us.moomoo_feed"]
    runner_proc = next(p for p in spawner.procs if "paper_runner" in p.cmd[2])
    runner_proc.rc = 1                                           # crash
    s.tick(morning + timedelta(seconds=20))
    assert q(conn, "SELECT count(*) FROM risk_event WHERE rule_code = 'SERVICE_CRASHED'") == [(1,)]
    s.tick(morning + timedelta(seconds=25))                      # still backing off (10s from crash at +20)
    assert sum("paper_runner" in p.cmd[2] for p in spawner.procs) == 1
    s.tick(morning + timedelta(seconds=31))
    assert sum("paper_runner" in p.cmd[2] for p in spawner.procs) == 2
    s.tick(at(*WED, 16, 1))                                      # window over: clean stop (SIGINT)
    latest = [p for p in spawner.procs if "paper_runner" in p.cmd[2]][-1]
    assert latest.signals and "paper_runner" not in s.procs


def test_runner_not_started_without_token_and_reminder_sent(sched):
    s, conn, _, spawner, token, _ = sched
    s.jobs = ()
    token["ok"] = False
    s.tick(at(*WED, 9, 5))
    assert [p.cmd[2] for p in spawner.procs] == ["services.alerts.telegram", "services.us.daily", "services.us.moomoo_feed",
                                                 "services.news.watcher", "services.commodities.watcher"]
    assert q(conn, "SELECT kind FROM alert_outbox") == [("reminder",)]


def test_singleton_lock_blocks_second_instance(test_db):
    import psycopg

    from shared.utils.settings import database_url
    from shared.utils.singleton import AlreadyRunning, acquire
    url = database_url().rsplit("/", 1)[0] + "/trading_test"
    with psycopg.connect(url, autocommit=True) as a, psycopg.connect(url, autocommit=True) as b:
        acquire(a, "paper_runner")
        with pytest.raises(AlreadyRunning):
            acquire(b, "paper_runner")
        acquire(b, "scheduler")                       # different service: fine
    with psycopg.connect(url, autocommit=True) as c:   # holder gone -> lock released
        acquire(c, "paper_runner")


def test_strategy_paper_runs_weekdays_0755_to_2345():
    svc = next(s for s in SERVICES if s.name == "strategy_paper")
    assert svc.needs_token and svc.cmd[-1] == "services.options.strategy_paper"
    thu = lambda h, m: datetime(2026, 12, 17, h, m, tzinfo=IST)
    assert not service_should_run(svc, thu(7, 50))
    assert service_should_run(svc, thu(12, 0)) and service_should_run(svc, thu(23, 40))
    assert not service_should_run(svc, thu(23, 50))
    assert not service_should_run(svc, datetime(2026, 12, 19, 12, 0, tzinfo=IST))   # Saturday
