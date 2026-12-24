# Setup

From an empty computer to the first paper-trading day. With Claude Code, open this folder and say "set this up for me".
Everything here is paper trading: no step connects to real-money orders.

Tested on macOS (Apple silicon). Linux should work but hasn't been tested. On Windows, use WSL2 with Ubuntu and follow
the Linux notes; running directly on Windows is not supported.

## 1. What you need

| Program | Version | Needed for |
|---|---|---|
| Git | any recent | getting the code |
| Python | 3.12 or 3.13 | running everything |
| Docker with Compose v2 | any recent | the Postgres database, Redis and MLflow |
| Moomoo OpenD | current | US prices and paper trades (optional) |

Allow about 10 GB of free disk space. The computer must stay on and awake during market hours.

| Account | Needed for |
|---|---|
| Zerodha Kite Connect app, from [developers.kite.trade](https://developers.kite.trade) | Indian prices. Check the current fee; historical data must be included |
| Telegram bot | alerts and approvals (recommended) |
| [Tiingo](https://www.tiingo.com) API key | US daily prices (optional) |
| Moomoo account with paper trading | US paper trades (optional) |

Another Indian broker instead of Kite: see "Connect another broker" in `CLAUDE.md`.

## 2. Install the programs

**macOS**
- Git: run `xcode-select --install`.
- Python: install 3.13 from [python.org/downloads](https://www.python.org/downloads/).
- Docker: install [Docker Desktop](https://docs.docker.com/desktop/setup/install/mac-install/), then open it once and
  wait until it says it is running.

**Ubuntu 24.04, or WSL2**
- `sudo apt update && sudo apt install -y git python3 python3-venv`
- Docker: follow [Docker's Ubuntu steps](https://docs.docker.com/engine/install/ubuntu/), then
  [allow your user to run it](https://docs.docker.com/engine/install/linux-postinstall/). WSL2 can use Docker Desktop.
- The Kite login is saved in the system keyring. A server without a desktop needs a keyring backend set up first.

Check them. Each line should print a version, and the last should print a table without an error:

```bash
git --version
python3 --version
docker compose version
docker ps
```

## 3. Get the code and its packages

Replace `<repo address>` with this repository's address. If `python3` is older than 3.12, use `python3.13` instead.

```bash
git clone <repo address> algo-trading
cd algo-trading
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -e ".[kite,moomoo,research,dev]"
```

## 4. Settings

```bash
cp .env.example .env
chmod 600 .env
```

Open `.env` in a text editor. Git ignores it; never share it or paste it into a chat.

| Setting | What to enter |
|---|---|
| `POSTGRES_PASSWORD` | a new password. Use letters and numbers only |
| `DATABASE_URL`, `MLFLOW_BACKEND_URI` | the same password in place of `replace_me` |
| `KITE_API_KEY`, `KITE_API_SECRET` | from your Kite Connect app |
| `KITE_REDIRECT_URL` | exactly the redirect address set in that app, e.g. `http://127.0.0.1:8080/callback` |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | see step 7 |
| `TIINGO_API_KEY` | optional, for US daily prices |
| `BROKER_MODE` | leave as `paper` |
| `TRADING_ENABLED` | `false` for now; step 8 changes it. It only allows new PAPER trades |

Leave the other settings as they are.

## 5. Start the database

```bash
docker compose up -d
docker compose ps
```

`postgres` should say "healthy" within a minute. The first start creates every table from `sql/`. That happens only
once: after an update that adds a file to `sql/`, apply the new file yourself.

If port 5432 is already in use, stop the other Postgres first.

## 6. Check the installation

```bash
.venv/bin/python -m pytest -q
.venv/bin/python -m services.scheduler.scheduler status
```

All tests should pass; if many are skipped, the database isn't reachable. "Token: INVALID" is normal before the login.

## 7. Connect the accounts

**Kite** (daily, after 06:00 IST, because the login expires then):

```bash
.venv/bin/python scripts/kite_login.py
.venv/bin/python -m shared.broker.market check
```

**Telegram:** create a bot with @BotFather, put its token in `.env`, and send the bot any message. The first command
shows your chat ID for `.env`; the second sends a test message.

```bash
.venv/bin/python -m services.alerts.telegram find-chat
.venv/bin/python -m services.alerts.telegram test
```

**Moomoo (optional):** install [OpenD](https://www.moomoo.com/download/OpenAPI), log in, and leave it running on port
11111. Without it, set `paper.broker: sim` in `config/us.yml`.

## 8. First data and first run

Download the list of Indian stocks and their price history. The history takes a long time; it can be stopped and run
again, and carries on where it left off.

```bash
.venv/bin/python -m services.instrument_sync.sync
.venv/bin/python -m services.backfill.backfill
.venv/bin/python -m services.scanner.run_daily
```

For backtests, also build the point-in-time stock list:

```bash
.venv/bin/python -m services.backfill.backfill --interval day --universes NSE_EQ_ALL
.venv/bin/python -m services.universe.liquid
```

A new installation starts with paper trading switched off. When you're ready, set `TRADING_ENABLED=true` in `.env`, then:

```bash
.venv/bin/python -m services.risk_engine.kill_switch clear GLOBAL --by me
.venv/bin/python -m services.risk_engine.kill_switch status
```

Read the settings in `config/risk.yml`, `config/score_alerts.yml` and `config/us.yml` before the first run: some strategies
place paper trades by themselves. Then start everything, and leave the window open:

```bash
.venv/bin/python -m services.scheduler.scheduler run
```

On a Mac, stop it from sleeping, in a second window:

```bash
caffeinate -i -s
```

To start the scheduler automatically instead, see the files in `deploy/`. Change the folder paths in them first.

## Every trading day

1. Docker is running, and so is OpenD if you use Moomoo.
2. Log in to Kite after 06:00 IST.
3. The scheduler is running and the computer is awake and plugged in.
4. `.venv/bin/python -m services.scheduler.scheduler status` looks right.

## If something goes wrong

| What you see | What to do |
|---|---|
| `Cannot connect to the Docker daemon` | Start Docker Desktop and wait until it is running |
| Tests skipped, or "connection refused" | `docker compose ps`; start the database again |
| `password authentication failed` | The password in `DATABASE_URL` differs from `POSTGRES_PASSWORD`. The database keeps the password from its first start |
| `TokenException` or "token rejected" | Log in to Kite again |
| `another scheduler is already running` | One is still running or shutting down. Wait 30 seconds and try again |
| "holds kite instrument numbers" | You changed broker. Use a new database |
