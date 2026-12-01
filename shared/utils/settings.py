"""Environment loading shared by host-side scripts and containers."""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_loaded = False


def load_env() -> None:
    """Load .env without overriding variables already set in the environment."""
    global _loaded
    if not _loaded:
        from dotenv import load_dotenv  # noqa: PLC0415
        load_dotenv(ROOT / ".env", override=False)
        _loaded = True


def in_container() -> bool:
    return Path("/.dockerenv").exists()


def _host_rewrite(url: str, service: str) -> str:
    # Compose service names only resolve inside the Docker network.
    return url if in_container() else url.replace(f"@{service}:", "@127.0.0.1:").replace(f"//{service}:", "//127.0.0.1:")


def database_url(driver: str = "psycopg") -> str:
    """libpq-style URL for psycopg (driver='psycopg') or SQLAlchemy (driver='sqlalchemy')."""
    load_env()
    url = _host_rewrite(os.environ["DATABASE_URL"], "postgres")
    return url.replace("postgresql+psycopg://", "postgresql://") if driver == "psycopg" else url


def redis_url() -> str:
    load_env()
    return _host_rewrite(os.environ.get("REDIS_URL", "redis://redis:6379/0"), "redis")
