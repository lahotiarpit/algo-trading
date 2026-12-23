"""Shared fixtures. Integration tests run against a throwaway `trading_test` database."""
from pathlib import Path

import pytest

SQL_DIR = Path(__file__).parents[1] / "sql"
SCHEMA_FILES = ("001_initial_schema.sql", "003_instrument_sync.sql", "004_backfill.sql", "005_scanner.sql", "006_execution.sql", "007_alerts.sql", "008_paper_runner.sql", "009_telegram_commands.sql", "010_us_market.sql", "011_us_paper.sql", "012_us_quotes.sql", "013_us_moomoo.sql", "014_options_paper.sql", "015_news.sql", "016_equity_paper.sql", "017_commodities.sql", "018_mcx_paper.sql", "019_strategy_paper.sql", "020_news_ai.sql", "021_market_source.sql")


@pytest.fixture
def test_db():
    psycopg = pytest.importorskip("psycopg")
    from shared.utils.settings import database_url

    admin_url = database_url().rsplit("/", 1)[0] + "/postgres"
    try:
        admin = psycopg.connect(admin_url, autocommit=True, connect_timeout=3)
    except Exception:
        pytest.skip("Postgres not reachable")
    admin.execute("DROP DATABASE IF EXISTS trading_test WITH (FORCE)")
    admin.execute("CREATE DATABASE trading_test")
    conn = psycopg.connect(admin_url.rsplit("/", 1)[0] + "/trading_test")
    for f in SCHEMA_FILES:
        conn.execute((SQL_DIR / f).read_text())
    conn.commit()
    yield conn
    conn.close()
    admin.execute("DROP DATABASE IF EXISTS trading_test WITH (FORCE)")
    admin.close()


def q(conn, sql, *args):
    with conn.cursor() as cur:
        cur.execute(sql, args)
        return cur.fetchall()
