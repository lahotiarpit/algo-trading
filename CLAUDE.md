# Algo trading platform

Backtesting, scanning, alerts and PAPER trading, with a scheduler and Telegram messages. It ships with two brokers:
Zerodha Kite (India) and Moomoo (US). You can connect others; see "Connect another broker" below.
**Installing on a new computer: follow `SETUP.md`.** Design background: `README_Algo_Trading_Platform.md`. If `CLAUDE.local.md` exists, it holds this user's own setup and rules.

In this file, "the user" is whoever runs this copy, and "the broker" is whichever trading app they connected.

## Never

- **Real money:** this platform is paper only. Never place, change or cancel a real order, and never add a way to do so.
  That includes any broker connector or MCP tool that reaches a real account.
- **Orders that aren't ours:** only touch orders this platform placed (Moomoo ones carry an `algo:` remark). The rest
  belong to the user.
- **Secrets:** never print, paste or commit passwords, tokens, API keys or `.env`.
- **Logins and kill switches:** the user logs in to the broker and clears kill switches. Give them the command.
- **The user's processes:** don't stop or restart the scheduler or its services without a yes.
- **`logs/` and `data/`:** git ignores both, so deletions can't be undone. `logs/` also records which holdouts are used.

## Ask first

- Commit, push or merge only when asked. If on `main`, make a branch first.
- Changing a live rule (entries, exits, risk, which strategies trade) is the user's decision.
- Turning on anything that costs money, such as the AI news reader in `config/news.yml`.

## Setting up for a new user

Follow `SETUP.md` step by step, and check each step's result before the next. Look first at what is already installed.
Ask before installing any program. The user creates their own accounts and keys, and types secrets into `.env`
themselves. Never ask for a secret in chat.

## Connect another broker

Ask the user which broker, which market, and whether it offers an official API with a paper account. Read that API's
current documentation; never guess its calls. Use official APIs only, not screen scraping or a shared password.

**What is already broker-neutral:** `services/backtester`, `services/scanner`, `services/feature_engine` and
`services/risk_engine`. `services/execution/engine.py` talks to the `Broker` interface in `shared/broker/base.py`, and
`shared/broker/paper.py` simulates fills, so a broker with prices but no paper account still works. Their default costs and
benchmark are Indian.

**Another broker for India:** `INDIA_BROKER` in `.env` picks the price source (default `kite`).
1. Add `shared/broker/india/<name>.py`. The calls and result shapes it must offer are described in
   `shared/broker/india/__init__.py`; `kite.py` beside it is the working example. No other code needs to change.
2. Give it its own login script if the broker needs a login. Leave `scripts/kite_login.py` to Kite.
3. Use a NEW database: put its address in `DATABASE_URL`, apply `sql/*.sql`, then run the instrument sync and backfill.
   Every broker numbers stocks differently, so the code refuses a database that holds another broker's numbers.
4. Set `INDIA_BROKER=<name>`, then run `.venv/bin/python -m shared.broker.market check` until it reports no problems.
   Restart the scheduler.
5. Request sizes and pacing in `services/backfill/backfill.py` are Kite's limits. Split or slow requests in the adapter.

Always get prices through `get_market()` in `shared/broker/market.py`. It has no order calls, by design: don't add any.

**Another broker for the US:**
1. Prices: copy the pattern in `services/us/moomoo_feed.py`, which fills the `us_quote` table.
2. Orders: copy `MoomooPaper` in `services/us/moomoo_broker.py`: `place`, `cancel`, `orders`, `positions`, `account`.
3. The name `moomoo` is still fixed in `services/us/paper.py`, `services/us/moomoo_feed.py`,
   `services/us/moomoo_broker.py`, `scripts/dashboard_snapshot.py` and a database check in `sql/013_us_moomoo.sql`.
   Update them all. With `paper.broker: sim` in `config/us.yml`, trades are simulated and no order goes to a broker.

**Another country:** also change market hours, holidays, currency, symbols and costs. Indian hours and `NSE:` symbols
are written into many services, so treat this as a project, not a setting. Plan it with the user first.

**Every broker adapter must:**
- Refuse anything except the paper account, checked on every call. Test that it refuses.
- Save the order before sending it, with our own id attached if the broker allows it.
- Treat an error while sending as "unknown", not "failed". Check the broker's records, including earlier days, before
  sending again.
- Respect the broker's rate limits, and handle an expired login without crashing.
- Have tests that use a fake broker, never the real service.
- Use costs from the broker's current price list, with the date checked, in `config/costs.yml`.

## Research rules

- Write the rule, costs and pass marks in `config/research_*.yml` BEFORE seeing any result.
- Add every new idea to `config/ideas_tested.yml` before running it, so the luck check counts it.
- A holdout is used once, only after a pass and with the user's yes. Never delete its marker to run it again.
- Changing a failed rule and retesting it on the same data is data snooping. Say so, and count it as another idea.
- Report results after costs and slippage. Use point-in-time universes, so failed companies aren't left out.
- Results from one market or broker's costs don't carry over to another. Test again.
- No strategy in this repo is validated. Never call one proven.

## Reporting

- Plain words, short, result first. Use the market's own currency and time zone.
- State facts, not personal investment advice. Never tell the user to buy or sell.
- Work out numbers with code or a query, never by estimate.
- Say what failed, what was assumed and what wasn't tested.

## Commands

```bash
.venv/bin/python -m pytest -q                                # full suite
.venv/bin/python -m services.scheduler.scheduler status      # jobs, services, login
.venv/bin/python -m services.risk_engine.kill_switch status  # are new entries allowed?
.venv/bin/python scripts/kite_login.py --status              # Kite users: is the login still accepted?
.venv/bin/python -m shared.broker.market                     # which Indian broker, and whose data is stored
```

## Good to know

- Tests need Postgres running and share one `trading_test` database: never run two pytest processes at once.
- Running services keep their old code until restarted. After changing one, say so and give the command.
- The computer's clock may not be on market time. Convert it, for example `TZ=Asia/Kolkata date`.
- Query the database with psycopg through `shared.utils.settings.database_url`; `psql` may not be installed.
