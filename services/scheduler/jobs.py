"""Daily schedule (IST) and the pure timing rules behind it (README §32).

A job runs once per day when: today matches its day rule, the time is at/after ``at``,
it is before ``catch_up_until`` (so a Mac that slept through 16:05 still runs the pipeline
at 19:00, but not the next morning), and no successful run is recorded for today.
Exchange holidays aren't modelled: jobs are idempotent and the stale-data rule blocks
trading when prices don't move.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
PY = ".venv/bin/python"


@dataclass(frozen=True)
class Job:
    name: str
    at: time
    catch_up_until: time
    steps: tuple[tuple[str, ...], ...]        # commands run in order; stop at the first failure
    days: str = "weekdays"                     # "weekdays" | "friday"
    needs_token: bool = True
    timeout_s: int = 3600


@dataclass(frozen=True)
class Service:
    name: str
    cmd: tuple[str, ...]
    start: time | None = None                  # None = always on
    stop: time | None = None
    days: str = "always"                       # "always" | "weekdays"
    needs_token: bool = False


JOBS: tuple[Job, ...] = (
    Job("instrument_sync", time(8, 45), time(15, 0),
        ((PY, "-m", "services.instrument_sync.sync"),), timeout_s=900),
    Job("eod_pipeline", time(16, 5), time(23, 30), (
        (PY, "-m", "services.backfill.backfill"),
        (PY, "-m", "services.scanner.run_daily"),
        (PY, "-m", "services.execution.cli", "build"),
    ), timeout_s=3 * 3600),
    Job("weekly_universe", time(18, 0), time(23, 30), (
        (PY, "-m", "services.backfill.backfill", "--interval", "day", "--universes", "NSE_EQ_ALL"),
        (PY, "-m", "services.universe.liquid"),
    ), days="friday", timeout_s=3 * 3600),
)

SERVICES: tuple[Service, ...] = (
    Service("telegram_alerts", (PY, "-m", "services.alerts.telegram", "run")),
    Service("paper_runner", (PY, "-m", "services.execution.paper_runner"),
            start=time(9, 0), stop=time(16, 0), days="weekdays", needs_token=True),
    Service("us_daily", (PY, "-m", "services.us.daily")),      # its own process: can take hours, must not block JOBS
    Service("us_quotes", (PY, "-m", "services.us.moomoo_feed")),  # read-only Moomoo prices; idles outside US hours
    Service("news_watch", (PY, "-m", "services.news.watcher")),  # stock news + price shocks -> Telegram (alerts only)
    Service("commodity_watch", (PY, "-m", "services.commodities.watcher")),  # MCX crude/gold/gas + news (alerts only)
    Service("score_alerts", (PY, "-m", "services.intraday.score_alerts"),  # stock score 100 -> Telegram (alerts only)
            start=time(9, 10), stop=time(15, 40), days="weekdays", needs_token=True),
    Service("in_play", (PY, "-m", "services.intraday.in_play"),  # stocks in play: automatic PAPER trades
            start=time(9, 5), stop=time(15, 40), days="weekdays", needs_token=True),
    Service("strategy_paper", (PY, "-m", "services.options.strategy_paper"),  # rule-driven option paper trades
            start=time(7, 55), stop=time(23, 45), days="weekdays", needs_token=True),  # (NIFTY, SENSEX, GOLDM, CRUDEOIL)
)

TOKEN_REMINDER_FROM, TOKEN_REMINDER_UNTIL = time(8, 30), time(15, 30)
TOKEN_REMINDER_EVERY_MIN = 30


def ist(now: datetime) -> datetime:
    return now.astimezone(IST)


def day_matches(rule: str, d: date) -> bool:
    if rule == "always":
        return True
    if rule == "weekdays":
        return d.weekday() < 5
    if rule == "friday":
        return d.weekday() == 4
    raise ValueError(rule)


def job_due(job: Job, now: datetime, last_success: date | None) -> bool:
    t = ist(now)
    return (day_matches(job.days, t.date()) and job.at <= t.time() < job.catch_up_until
            and last_success != t.date())


def service_should_run(svc: Service, now: datetime) -> bool:
    t = ist(now)
    if not day_matches(svc.days, t.date()):
        return False
    if svc.start is None:
        return True
    return svc.start <= t.time() < svc.stop


def token_reminder_due(now: datetime, last_reminder: datetime | None) -> bool:
    t = ist(now)
    if t.weekday() >= 5 or not (TOKEN_REMINDER_FROM <= t.time() < TOKEN_REMINDER_UNTIL):
        return False
    return last_reminder is None or (now - last_reminder).total_seconds() >= TOKEN_REMINDER_EVERY_MIN * 60


@dataclass
class Backoff:
    """Restart delays for a crashing service: 10s, 20s, 40s ... capped at 10 minutes."""
    base: float = 10.0
    cap: float = 600.0
    failures: int = 0
    next_ok_at: datetime | None = None
    history: list = field(default_factory=list)

    def crashed(self, now: datetime) -> float:
        self.failures += 1
        delay = min(self.cap, self.base * 2 ** (self.failures - 1))
        self.next_ok_at = now.fromtimestamp(now.timestamp() + delay, tz=now.tzinfo)
        return delay

    def may_start(self, now: datetime) -> bool:
        return self.next_ok_at is None or now >= self.next_ok_at

    def reset(self) -> None:
        self.failures, self.next_ok_at = 0, None
