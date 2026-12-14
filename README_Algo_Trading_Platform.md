# Algo Trading and Investing Platform

A step-by-step build guide for an India-first algorithmic trading, research, paper-trading, and controlled live-execution platform using Azure, Python, PostgreSQL, Redis, MLflow, Docker, and Zerodha Kite.

> **Safety and scope:** Build in this order: research, backtesting, paper trading, manual approval, then small live positions. Do not allow an LLM or MCP agent to bypass deterministic risk controls. Verify current broker, exchange, tax, data-licensing, and regulatory requirements before live use.

## 0. What is built today (December 2026)

Sections 1 onward are the original build guide. This section describes what actually runs now. **Everything is paper trading:** nothing here sends an order to Zerodha, and the US side uses only the Moomoo *paper* (SIMULATE) account.

### 0.1 Daily operation

```bash
.venv/bin/python scripts/kite_login.py            # each morning (token expires 06:00 IST); --force if Kite rejects it
.venv/bin/python -m services.scheduler.scheduler run      # leave running; Ctrl-C stops it and its services
.venv/bin/python -m services.scheduler.scheduler status   # schedules, last runs and service heartbeats
.venv/bin/python scripts/dashboard_snapshot.py    # writes data/dashboard/*.csv for the desk
```

For live US prices and orders, start Moomoo OpenD (port 11111) and log in to it yourself before the US open.

If a quote outage sets the `BROKER_DISCONNECTED` kill switch, you clear it yourself:
`.venv/bin/python -m services.risk_engine.kill_switch clear BROKER_DISCONNECTED --by <you>`.

### 0.2 Services the scheduler supervises (`services/scheduler/jobs.py`)

| Service | Hours (IST) | What it does |
|---|---|---|
| `telegram_alerts` | always | Sends the alert outbox to Telegram and handles the Approve / Reject buttons |
| `paper_runner` | weekdays 09:00–16:00 | India VCP paper account: fills approved buy-stops, runs stops and exits |
| `us_daily`, `us_quotes` | always | US VCP scan and plans; live Moomoo prices, and paper orders in the Moomoo account |
| `news_watch` | always | Stock news (ET Markets, Mint, Moneycontrol) plus price shocks for the F&O stocks; a move is sent only when there is related news |
| `commodity_watch` | always | MCX crude, gold and natural gas futures: news, and big moves when there is news; feeds the desk |
| `score_alerts` | weekdays 09:10–15:40 | 7-indicator score alerts on the day's top movers, and warnings on open stock paper trades (0.4) |

Jobs: `instrument_sync` at 08:45, `eod_pipeline` at 16:05 (backfill → VCP scan → candidates), and `weekly_universe` on Fridays at 18:00.

### 0.3 Manual paper ledgers (`services/options/`)

Each ledger is kept apart from the VCP account. Fills come from live Kite quotes: buys fill at the best offer and sells at the best bid. Charges follow Zerodha's published rates (verify them before relying on them). Every fill and exit goes to Telegram.

| Ledger | Command | Notes |
|---|---|---|
| Stocks | `equity_paper buy SYM --limit P --qty N --stop S --targets T1 [T2] [--intraday]` | Long; it can be held overnight unless you pass `--intraday`. Two targets split the quantity into two legs. |
| Stock shorts | `equity_paper sell SYM --limit P --qty N --stop S --targets T` | Always intraday, like a cash MIS short. The stop is above the entry and the target below. Squared off at 15:20. |
| | `equity_paper set ID --stop S --target T` / `exit ID` / `list` | `set` takes effect at once |
| NIFTY options | `manual_paper buy SYMBOL --limit P [--lots N] [--target-pts X] [--stop-pts Y]` | Buys only |
| MCX futures | `mcx_paper trade CRUDEOIL --side buy/sell --limit P` (or `--market`) `--lots N --stop S --targets T1 [T2] [--intraday]` | Long or short, nearest contract unless `--contract`; `check` shows risk, charges and margin first (Kite margin calculator) |
| Rule-driven options | `strategy_paper` (runs 07:55–23:45) | GOLDM uses the 9/21 cross; NIFTY, SENSEX and CRUDEOIL use MTBPM. When a rule fires it buys the first OTM option, at an expiry at least 3 days out. |

Run each one as `.venv/bin/python -m services.options.<ledger> ...`. The watchers survive network drops (`live_quote.LiveQuotes`), and if one crashes it sends a Telegram message.

### 0.4 Intraday rules (`services/intraday/vwap_stocks.py`, `mtbpm.py`)

All rules run on 5-minute bars.
- Indicators: VWAP resets each session. EMA 9/21, RSI(14), MACD(12,26,9) and ADX(14) run continuously across days. Volume is compared with the average for the same time of day over the previous 20 sessions.

- **9/21 EMA cross**:
  - Long: EMA 9 crosses above EMA 21, close above VWAP, RSI 55–70 and volume ≥ 1.5×.
  - Short: the mirror image.
- **7-indicator score (score7)**: bull score = 15V + 15E + 15R + 20M + 15A + 10Q + 10S, out of 100. The bear score is the mirror image. A signal is the bar on which the score first reaches 100.

  | Term | Points | Bull condition |
  |---|---|---|
  | V | 15 | close above VWAP |
  | E | 15 | EMA 9 above EMA 21 |
  | R | 15 | RSI above 55 and rising |
  | M | 20 | MACD above its signal line, histogram rising |
  | A | 15 | ADX above 20 and +DI above −DI |
  | Q | 10 | volume above 1.5× |
  | S | 10 | SuperTrend(10, 3) up |

- **MTBPM** (multi-timeframe breakout and pullback):
  - 60-minute EMA 20 above EMA 50 and rising.
  - A 15-minute pullback to EMA 20, with RSI above 45.
  - A 5-minute break of the prior bar's high, closing in the top quarter of its range.
  - Volume above 1.5× and price above VWAP.
  - Stop 1.5 × ATR.
- **Trade management** used in the tests and paper trades:
  - Stop at the low (long) or high (short) of the signal bar and the two bars before it.
  - Minimum stop 0.2%; trades whose stop would be wider than 1.5% are skipped.
  - Target 2R; square-off 15:15–15:20 (MCX 23:30).
- **Score alerts** (`services/intraday/score_alerts.py`, `config/score_alerts.yml`):
  - Each bar it ranks the F&O stocks by day change and takes the top 5 gainers and top 5 losers.
  - It alerts when a gainer's bull score, or a loser's bear score, first reaches 100. At most one alert per stock per side per day, 09:15–15:10.
  - For today's open stock paper trades, it warns when the trade's own score falls from 100 to below 100, and once when the opposite score reaches 70.
  - Run `--once` for a dry run.

### 0.5 Research results (pre-registered; configs in `config/research_*.yml`)

The rules and the pass mark were written down before each run, and the walk-forward tests use a point-in-time universe. **No strategy has passed so far.** The alerts and paper runners exist so the rules can be watched live, not because they make money.

| Test | Result |
|---|---|
| VCP swing (LIQUID200, survivorship-free) | Out-of-sample CAGR 1.8%, Sharpe 0.33: no edge |
| Seven daily hypotheses (round 1) | None validated; the best (H6) failed the one-time holdout |
| Early VCP entry (E1) | Failed its drawdown test; the extra return came from doubled exposure |
| RSI(2) pullbacks | CAGR −5.6% vs equal-weight 18.1% |
| Results drift (long+short, hedged or not) | CAGR about 13%, Sharpe about 1.4, max DD −10/−12%: failed CAGR vs equal weight |
| Intraday stock rules, 224 stocks (5-min) | All lose after costs. Net R per trade: cross −0.17, 4-score −0.23, 6-score −0.27, **score7 −0.11**, score7 on 15-min with 3R −0.07, ORB six-filter −0.37, MTBPM −0.31 |
| 9/21 cross and MTBPM on NATURALGAS (Oct–Dec 2026) | Cross −9.9R over 43 trades, MTBPM −7.4R over 34 trades |

The intraday holdout (the last ~60 sessions) is still untouched. Each new variant tried after a failure raises the chance of a lucky pass.

### 0.6 Desk and data

- `scripts/dashboard_snapshot.py` writes the CSVs behind the "Algo Trading Desk" dashboard. The data covers:
  - India and Moomoo accounts, positions and orders;
  - the US watchlist;
  - options, stock and MCX paper trades;
  - MCX quotes and news.
- Schema files are in `sql/`, numbered 001–020. The tests build a throwaway `trading_test` database from them (`tests/conftest.py`). Run `.venv/bin/python -m pytest -q`.
- The optional AI news reader (`services/news/classify.py`, `ai.enabled` in `config/news.yml` and `config/commodities.yml`) is **off**. It needs a paid Anthropic API key; a Claude Pro plan does not include API access.

## 1. Target architecture

```text
Zerodha Kite WebSocket/REST
        |
        v
Market Data Service ---> Redis Streams ---> Tick/Candle Workers ---> PostgreSQL
                                                        |
                                                        v
                                                  Feature Engine
                                                        |
                    +-------------------+---------------+------------------+
                    |                   |                                  |
                    v                   v                                  v
               VCP Scanner       Fundamental/DCF                     Options Engine
                    |                   |                                  |
                    +-------------------+------------------+---------------+
                                                           v
                                                     Candidate Ranker
                                                           |
                                              +------------+------------+
                                              |                         |
                                              v                         v
                                         Backtester                 AI Research
                                              |                    Agent + Kite MCP
                                              v                         |
                                            MLflow                      v
                                                               Proposed trade plan
                                                                        |
                                                                        v
                                                                Deterministic Risk
                                                                        |
                                                               Paper/Manual approval
                                                                        |
                                                                        v
                                                               Kite Execution Engine
```

## 2. Recommended stack

| Layer | Technology |
|---|---|
| Cloud | Microsoft Azure |
| Compute | Ubuntu 24.04 LTS Azure VM |
| Runtime | Python 3.12 |
| Containers | Docker Engine and Docker Compose |
| Transaction and research data | PostgreSQL 16 |
| Queue/cache | Redis 7 |
| India market data and execution | Zerodha Kite Connect REST and WebSocket |
| Agent tools | Existing Zerodha Kite MCP access |
| Data processing | pandas, NumPy, Polars optional |
| Indicators | TA-Lib or pandas-ta |
| ML | scikit-learn; XGBoost optional |
| Experiment tracking | MLflow |
| Artifact storage | Azure Blob Storage |
| Research orchestration | LangGraph or a small custom tool loop |
| Dashboard | Streamlit |
| Monitoring | Azure Monitor plus Telegram, Teams, or email alerts |
| Source control | GitHub or Azure DevOps |

## 3. Prerequisites

Prepare the following before deployment:

- Azure subscription with permission to create a VM, network security group, storage account, and Key Vault.
- Zerodha developer application and Kite Connect credentials if your MCP does not expose raw streaming and order APIs.
- Zerodha Kite MCP endpoint or local server configuration.
- SSH key pair.
- Git repository.
- A domain name is optional but recommended if MLflow or Streamlit will be exposed through HTTPS.

Create a local secret inventory, but never commit it:

```text
KITE_API_KEY
KITE_API_SECRET
KITE_ACCESS_TOKEN
KITE_MCP_URL_OR_COMMAND
POSTGRES_USER
POSTGRES_PASSWORD
POSTGRES_DB
REDIS_URL
MLFLOW_TRACKING_URI
AZURE_STORAGE_CONNECTION_STRING
TELEGRAM_BOT_TOKEN          # optional
TELEGRAM_CHAT_ID            # optional
TRADING_ENABLED=false
BROKER_MODE=paper
```

## 4. Provision the Azure VM

### 4.1 Initial size

For a personal or small-universe system, start with:

- 4 vCPU
- 16 GB RAM
- 128 GB Premium SSD
- Ubuntu 24.04 LTS
- Static public IP

Increase capacity only after measuring CPU, memory, storage IOPS, database size, and tick throughput.

### 4.2 Network rules

In the Azure network security group:

- Allow TCP 22 only from your fixed public IP.
- Do not expose PostgreSQL 5432 or Redis 6379 publicly.
- Expose 443 only if using an HTTPS reverse proxy.
- Keep MLflow 5000 and Streamlit 8501 private, or proxy them through HTTPS with authentication.

### 4.3 Connect and patch

```bash
ssh azureuser@YOUR_VM_IP
sudo apt update
sudo apt upgrade -y
sudo timedatectl set-timezone UTC
```

Keep server and database timestamps in UTC. Convert to `Asia/Kolkata` only in presentation and market-session logic.

## 5. Install Docker and Git

```bash
sudo apt install -y ca-certificates curl gnupg git jq unzip
sudo install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg | sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg
sudo chmod a+r /etc/apt/keyrings/docker.gpg

echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo $VERSION_CODENAME) stable" | sudo tee /etc/apt/sources.list.d/docker.list >/dev/null

sudo apt update
sudo apt install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo usermod -aG docker "$USER"
```

Log out and reconnect, then verify:

```bash
docker --version
docker compose version
```

## 6. Create the repository structure

```bash
mkdir -p ~/trading-platform/{services,shared,sql,config,tests,logs}
cd ~/trading-platform

mkdir -p services/{market_data,candle_builder,feature_engine,scanner,fundamentals,options_engine,backtester,risk_engine,execution,agents,dashboard,scheduler}
mkdir -p shared/{broker,data,models,utils}
```

Recommended layout:

```text
trading-platform/
├── docker-compose.yml
├── .env.example
├── pyproject.toml
├── config/
│   ├── instruments.yml
│   ├── risk.yml
│   └── strategies.yml
├── sql/
│   └── 001_initial_schema.sql
├── services/
│   ├── market_data/
│   ├── candle_builder/
│   ├── feature_engine/
│   ├── scanner/
│   ├── fundamentals/
│   ├── options_engine/
│   ├── backtester/
│   ├── risk_engine/
│   ├── execution/
│   ├── agents/
│   ├── dashboard/
│   └── scheduler/
├── shared/
│   ├── broker/
│   ├── data/
│   ├── models/
│   └── utils/
└── tests/
```

## 7. Configure environment variables

Create `.env.example` with placeholders, commit that file, and create an uncommitted `.env` on the VM.

```bash
cat > .env.example <<'ENV'
POSTGRES_USER=trader
POSTGRES_PASSWORD=replace_me
POSTGRES_DB=trading
DATABASE_URL=postgresql+psycopg://trader:replace_me@postgres:5432/trading
REDIS_URL=redis://redis:6379/0
KITE_API_KEY=replace_me
KITE_API_SECRET=replace_me
KITE_ACCESS_TOKEN=replace_daily_or_use_login_flow
BROKER_MODE=paper
TRADING_ENABLED=false
MLFLOW_TRACKING_URI=http://mlflow:5000
MLFLOW_ARTIFACT_ROOT=/mlartifacts
ENV

cp .env.example .env
chmod 600 .env
```

For production, place broker and cloud secrets in Azure Key Vault and inject them during deployment. Do not print secrets in application logs.

## 8. Create Docker Compose infrastructure

Start with PostgreSQL, Redis, MLflow, the API/services, and Streamlit. Use health checks and named volumes.

```yaml
services:
  postgres:
    image: postgres:16
    restart: unless-stopped
    environment:
      POSTGRES_USER: ${POSTGRES_USER}
      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD}
      POSTGRES_DB: ${POSTGRES_DB}
    volumes:
      - postgres_data:/var/lib/postgresql/data
      - ./sql:/docker-entrypoint-initdb.d:ro
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U ${POSTGRES_USER} -d ${POSTGRES_DB}"]
      interval: 10s
      timeout: 5s
      retries: 10
    networks: [trading]

  redis:
    image: redis:7-alpine
    restart: unless-stopped
    command: ["redis-server", "--appendonly", "yes"]
    volumes:
      - redis_data:/data
    healthcheck:
      test: ["CMD", "redis-cli", "ping"]
      interval: 10s
      timeout: 3s
      retries: 10
    networks: [trading]

  mlflow:
    build: ./services/mlflow
    restart: unless-stopped
    env_file: .env
    command: >
      mlflow server
      --host 0.0.0.0
      --port 5000
      --backend-store-uri postgresql+psycopg://${POSTGRES_USER}:${POSTGRES_PASSWORD}@postgres:5432/${POSTGRES_DB}
      --default-artifact-root /mlartifacts
    volumes:
      - mlflow_artifacts:/mlartifacts
    depends_on:
      postgres:
        condition: service_healthy
    networks: [trading]

  market-data:
    build: ./services/market_data
    restart: unless-stopped
    env_file: .env
    depends_on:
      postgres:
        condition: service_healthy
      redis:
        condition: service_healthy
    networks: [trading]

  dashboard:
    build: ./services/dashboard
    restart: unless-stopped
    env_file: .env
    ports:
      - "127.0.0.1:8501:8501"
    depends_on:
      postgres:
        condition: service_healthy
    networks: [trading]

networks:
  trading:

volumes:
  postgres_data:
  redis_data:
  mlflow_artifacts:
```

For production, replace local MLflow artifacts with Azure Blob Storage and consider Azure Database for PostgreSQL Flexible Server instead of the local PostgreSQL container.

## 9. Create the PostgreSQL schema

Create `sql/001_initial_schema.sql`.

```sql
CREATE TABLE IF NOT EXISTS instrument (
    instrument_token BIGINT PRIMARY KEY,
    exchange VARCHAR(20) NOT NULL,
    tradingsymbol VARCHAR(100) NOT NULL,
    name VARCHAR(200),
    segment VARCHAR(40),
    instrument_type VARCHAR(20),
    expiry DATE,
    strike NUMERIC(18,4),
    lot_size INTEGER,
    tick_size NUMERIC(18,6),
    active BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_instrument_exchange_symbol
ON instrument(exchange, tradingsymbol);

CREATE TABLE IF NOT EXISTS market_tick (
    instrument_token BIGINT NOT NULL REFERENCES instrument(instrument_token),
    ts TIMESTAMPTZ NOT NULL,
    last_price NUMERIC(18,6),
    volume BIGINT,
    oi BIGINT,
    bid_price NUMERIC(18,6),
    ask_price NUMERIC(18,6),
    raw JSONB,
    PRIMARY KEY (instrument_token, ts)
);

CREATE TABLE IF NOT EXISTS candle_1m (
    instrument_token BIGINT NOT NULL REFERENCES instrument(instrument_token),
    ts TIMESTAMPTZ NOT NULL,
    open NUMERIC(18,6) NOT NULL,
    high NUMERIC(18,6) NOT NULL,
    low NUMERIC(18,6) NOT NULL,
    close NUMERIC(18,6) NOT NULL,
    volume BIGINT NOT NULL DEFAULT 0,
    oi BIGINT,
    PRIMARY KEY (instrument_token, ts)
);

CREATE TABLE IF NOT EXISTS feature_snapshot (
    instrument_token BIGINT NOT NULL REFERENCES instrument(instrument_token),
    timeframe VARCHAR(10) NOT NULL,
    ts TIMESTAMPTZ NOT NULL,
    features JSONB NOT NULL,
    feature_version VARCHAR(50) NOT NULL,
    PRIMARY KEY (instrument_token, timeframe, ts, feature_version)
);

CREATE TABLE IF NOT EXISTS trade_candidate (
    id BIGSERIAL PRIMARY KEY,
    instrument_token BIGINT NOT NULL REFERENCES instrument(instrument_token),
    strategy VARCHAR(100) NOT NULL,
    generated_at TIMESTAMPTZ NOT NULL,
    direction VARCHAR(10) NOT NULL CHECK (direction IN ('LONG','SHORT')),
    score NUMERIC(8,4) NOT NULL,
    entry_low NUMERIC(18,6),
    entry_high NUMERIC(18,6),
    stop_price NUMERIC(18,6),
    target_price NUMERIC(18,6),
    expires_at TIMESTAMPTZ,
    rationale JSONB NOT NULL,
    status VARCHAR(30) NOT NULL DEFAULT 'PROPOSED'
);

CREATE TABLE IF NOT EXISTS broker_order (
    id BIGSERIAL PRIMARY KEY,
    client_order_id UUID NOT NULL UNIQUE,
    broker_order_id VARCHAR(100),
    instrument_token BIGINT NOT NULL REFERENCES instrument(instrument_token),
    side VARCHAR(10) NOT NULL CHECK (side IN ('BUY','SELL')),
    order_type VARCHAR(20) NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    limit_price NUMERIC(18,6),
    trigger_price NUMERIC(18,6),
    state VARCHAR(40) NOT NULL,
    attempt_no INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    broker_payload JSONB
);

CREATE TABLE IF NOT EXISTS execution_fill (
    id BIGSERIAL PRIMARY KEY,
    broker_order_id VARCHAR(100) NOT NULL,
    fill_id VARCHAR(100),
    filled_at TIMESTAMPTZ NOT NULL,
    quantity INTEGER NOT NULL,
    price NUMERIC(18,6) NOT NULL,
    fees NUMERIC(18,6) DEFAULT 0,
    raw JSONB
);

CREATE TABLE IF NOT EXISTS position (
    instrument_token BIGINT PRIMARY KEY REFERENCES instrument(instrument_token),
    quantity INTEGER NOT NULL,
    average_price NUMERIC(18,6) NOT NULL,
    realised_pnl NUMERIC(18,6) NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS risk_event (
    id BIGSERIAL PRIMARY KEY,
    event_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    severity VARCHAR(20) NOT NULL,
    rule_code VARCHAR(100) NOT NULL,
    message TEXT NOT NULL,
    context JSONB
);
```

For high tick volumes, partition `market_tick` by date. Retain raw ticks only as long as required; keep one-minute and higher candles for longer-term research.

## 10. Implement broker abstractions

Create common interfaces so paper trading and live trading are interchangeable.

```python
from abc import ABC, abstractmethod

class Broker(ABC):
    @abstractmethod
    def place_order(self, request): ...

    @abstractmethod
    def modify_order(self, order_id, request): ...

    @abstractmethod
    def cancel_order(self, order_id): ...

    @abstractmethod
    def get_orders(self): ...

    @abstractmethod
    def get_positions(self): ...

    @abstractmethod
    def get_margins(self): ...

class MarketDataProvider(ABC):
    @abstractmethod
    def subscribe(self, instrument_tokens, mode="quote"): ...

    @abstractmethod
    def get_historical(self, instrument_token, start, end, interval): ...
```

Implement these classes:

```text
PaperBroker(Broker)
ZerodhaBroker(Broker)
KiteMarketDataProvider(MarketDataProvider)
```

Treat the Kite MCP as an agent-facing tool boundary, not as the only always-on streaming component. Use direct WebSocket connectivity for ingestion when available and use MCP for research and controlled actions.

## 11. Implement Kite login and token handling

The access token must be refreshed according to the current Kite authentication flow. Build a small login/bootstrap command rather than hardcoding a token.

Required flow:

1. Create login URL from API key.
2. Complete broker login and second factor interactively.
3. Receive `request_token` on the registered redirect URL.
4. Exchange the request token for an access token using the API secret.
5. Store the token in an encrypted secret store.
6. Restart or signal the market-data service to use the new token.

Never log the API secret, request token, or access token.

## 12. Build instrument synchronisation

At startup and once daily before market open:

1. Download the instrument master.
2. Upsert instruments into PostgreSQL.
3. Mark removed or expired contracts inactive.
4. Create the active universe: NIFTY 200 plus current F&O instruments is a practical first scope.
5. Build derivative lookup keys using `underlying + expiry + strike + option_type`.

Avoid relying only on trading symbols because futures and options expire and symbols change.

## 13. Build real-time market-data ingestion

The market-data service should:

1. Open the Kite WebSocket.
2. Subscribe to configured tokens.
3. Receive ticks without doing heavy work in the callback.
4. Validate timestamps and instrument tokens.
5. Publish compact events to Redis Streams.
6. Persist raw ticks using batches.
7. Emit service telemetry.

Recommended Redis streams:

```text
market.ticks
market.order_updates
market.connection_events
signals.generated
orders.requested
risk.events
```

Use different subscription modes by need:

- `full`: active positions, near-the-money options, and immediate trading candidates.
- `quote`: scanner universe needing price, volume, and quote fields.
- `ltp`: broad watchlists requiring only last traded price.

Do not perform database inserts synchronously inside the WebSocket callback. Write to an in-memory queue or Redis first.

## 14. Add reconnection and data-gap recovery

Track:

```text
connection_state
last_tick_at
last_heartbeat_at
reconnect_attempt
active_subscriptions
```

Use capped exponential backoff:

```text
1s, 2s, 4s, 8s, 16s, 30s, then 60s maximum
```

After reconnection:

1. Authenticate.
2. Restore subscriptions and modes.
3. Compare the last persisted candle timestamp with the current time.
4. Backfill missing historical candles when the broker API supports the interval.
5. Mark any interval that cannot be reconstructed as incomplete.
6. Prevent trading while market data is stale.

Set a deterministic stale-data rule, for example: block new intraday orders if no valid tick has arrived for an actively traded instrument for more than 10 seconds during market hours. Tune this after observing normal feed behaviour.

## 15. Build one-minute candles

A candle worker consumes ticks and groups them by instrument and minute.

Rules:

- `open`: first tick price in the minute.
- `high`: maximum price.
- `low`: minimum price.
- `close`: last tick price.
- `volume`: preferably derive from cumulative exchange volume deltas, avoiding double counting.
- `oi`: final available open-interest value for derivative contracts.

At minute close, upsert the candle using `(instrument_token, ts)` as the idempotency key.

Then derive 5-minute, 15-minute, hourly, and daily candles from the canonical lower timeframe or retrieve authoritative historical candles for reconciliation.

## 16. Load historical data

Create a scheduled backfill service:

1. Select active instruments.
2. Identify missing intervals.
3. Request historical candles in broker-supported date windows.
4. Respect current API rate limits.
5. Retry transient failures with jitter.
6. Upsert candles idempotently.
7. Record gaps and failures.

Start with:

- NIFTY 200 daily history.
- F&O underlyings daily and five-minute history.
- One-minute history only for strategies that genuinely need it.

## 17. Build the feature engine

Calculate features with versioned, deterministic Python functions. Minimum daily feature set:

```text
EMA 10, 20, 50
SMA 50, 150, 200
ATR 14
RSI 14
ADX 14
20-day and 60-day volatility
20-day average volume
relative volume
52-week high and low
distance from 52-week high
relative strength versus NIFTY 50
```

Store feature values with a `feature_version`, for example `daily_v1`. Changing a formula must create a new version rather than silently changing historical results.

## 18. Implement a VCP scanner

Begin with an explicit approximation rather than subjective chart interpretation.

Example eligibility:

```text
Close > SMA50
SMA50 > SMA150
SMA150 > SMA200
Close no more than 15% below the 52-week high
At least two contracting price ranges
Volume declines during later contractions
```

Example score out of 100:

| Component | Weight |
|---|---:|
| Moving-average structure | 25 |
| Contraction quality | 25 |
| Relative strength | 20 |
| Volume contraction | 15 |
| Breakout proximity | 15 |

Return a ranked record, not only true/false:

```json
{
  "symbol": "EXAMPLE",
  "vcp_score": 87,
  "trend_score": 24,
  "contraction_score": 23,
  "relative_strength_score": 18,
  "volume_score": 13,
  "breakout_score": 9,
  "breakout_distance_pct": 1.8
}
```

## 19. Add fundamentals and DCF

Kite is not a complete financial-statement source. Select a properly licensed fundamental-data source before implementing this module.

Store point-in-time values with publication dates:

```text
Revenue
EBITDA and EBIT
Net income and EPS
Operating cash flow
Capital expenditure
Free cash flow
Debt and cash
Shares outstanding
ROE and ROCE
```

Avoid look-ahead bias: a backtest may use only information that was published by the simulated date.

DCF calculation:

```text
Enterprise value = present value of forecast FCF + present value of terminal value
Terminal value = FCF_n * (1 + terminal_growth) / (WACC - terminal_growth)
Equity value = enterprise value - debt + cash
Intrinsic value per share = equity value / diluted shares outstanding
```

Persist every assumption:

```json
{
  "forecast_years": 5,
  "revenue_growth": 0.10,
  "fcf_margin": 0.14,
  "wacc": 0.11,
  "terminal_growth": 0.05
}
```

Run sensitivity tables across WACC and terminal-growth ranges. Reject invalid combinations where terminal growth is greater than or equal to WACC.

## 20. Build separate candidate rankers

Do not mix intraday and positional rankings.

Example positional score:

| Factor | Weight |
|---|---:|
| VCP | 25% |
| Trend quality | 15% |
| Relative strength | 15% |
| Volume behaviour | 10% |
| Fundamental quality | 15% |
| DCF margin of safety | 10% |
| Market regime | 10% |

Version the weights as strategy configuration and log them in MLflow.

## 21. Build the options pipeline

Normalize each option using:

```text
underlying
expiry
strike
option_type: CE or PE
instrument_token
lot_size
```

Keep CE and PE processing streams separate, but join them with `underlying + expiry + strike` for chain analysis.

Capture:

```text
LTP
bid and ask
volume
open interest
change in open interest
implied volatility
Delta, Gamma, Theta, Vega where calculated
```

Do not execute an options strategy unless all legs pass liquidity checks and the risk engine evaluates net strategy risk. Hedged positions must be treated as an atomic strategy group in monitoring, even if broker execution occurs leg by leg.

## 22. Implement the event-driven backtester

Use the same strategy contract in backtest and live operation.

```python
class Strategy:
    def on_market_event(self, event): ...
    def generate_signals(self): ...
    def proposed_stop(self, signal): ...
    def exit_signals(self, portfolio_state): ...
```

Backtest flow:

```text
Historical event -> Strategy -> Signal -> Risk engine -> Simulated broker -> Fill -> Portfolio
```

Model at least:

- Brokerage and statutory transaction costs.
- Bid/ask spread.
- Slippage.
- Market impact for larger orders.
- Partial or missed fills where relevant.
- Corporate actions.
- Survivorship bias.
- Point-in-time universe membership.

Use walk-forward testing:

1. Train/configure on an earlier window.
2. Validate on a later unseen window.
3. Roll both windows forward.
4. Keep the final test period untouched until strategy selection is complete.

## 23. Configure MLflow

Create separate experiments, for example:

```text
vcp-positional-v1
nifty-intraday-breakout-v1
options-directional-v1
```

Log parameters:

```text
moving-average periods
contraction thresholds
relative-volume threshold
ATR stop multiplier
risk per trade
entry-validity duration
maximum attempts
slippage assumptions
```

Log metrics:

```text
CAGR
Sharpe ratio
Sortino ratio
maximum drawdown
profit factor
win rate
expectancy
trade count
average holding period
turnover
```

Log artifacts:

```text
configuration snapshot
equity curve
trade ledger
drawdown chart
feature importance
model file
source commit hash
data-version identifier
```

Never promote a strategy based only on win rate. Require adequate trade count, acceptable maximum drawdown, profitable out-of-sample results, and stability across reasonable parameter variations.

## 24. Add Agentic AI and Kite MCP

Create narrow agents instead of one unrestricted trading agent:

```text
Market Screener Agent
Technical Research Agent
Fundamental Research Agent
Valuation Agent
Risk Review Agent
Portfolio Summary Agent
```

Example read-only tools:

```text
get_quote
get_history
get_indicators
screen_vcp
get_ranked_candidates
get_financials
calculate_dcf
get_positions
get_margin
get_option_chain
```

Use strict structured outputs. Example research result:

```json
{
  "instrument_token": 123456,
  "strategy": "vcp_positional_v1",
  "direction": "LONG",
  "evidence": {
    "technical_score": 87,
    "fundamental_score": 78,
    "valuation_score": 66
  },
  "entry_zone": [1000.0, 1008.0],
  "invalidation": 975.0,
  "expires_at": "2026-12-02T05:00:00Z"
}
```

Agent controls:

- The agent may research, rank, and propose.
- Python functions calculate indicators, valuation, sizing, and limits.
- The deterministic risk service approves or rejects.
- Keep write-capable MCP tools disabled in research workflows.
- Require manual approval before live order submission during initial deployment.
- Record prompts, tool calls, source timestamps, outputs, and approvals without logging secrets.

## 25. Implement deterministic risk controls

Example starter policy for a ₹10,00,000 account:

```yaml
risk_per_trade_pct: 0.5
max_daily_loss_pct: 1.5
max_open_positions: 5
max_sector_exposure_pct: 30
max_single_position_pct: 20
max_order_attempts: 3
max_signal_age_minutes: 15
max_slippage_pct: 0.15
require_manual_approval: true
```

Position-sizing example:

```text
Capital = ₹10,00,000
Risk per trade = 0.5% = ₹5,000
Entry = ₹1,000
Stop = ₹980
Risk per share = ₹20
Raw quantity = floor(₹5,000 / ₹20) = 250 shares
```

The final quantity must also satisfy cash, margin, lot-size, concentration, liquidity, and maximum-position rules.

Pre-order checks:

1. Trading is enabled.
2. Broker mode is correct.
3. Market session is valid.
4. Data is fresh.
5. Candidate has not expired.
6. No duplicate or conflicting position exists.
7. Daily-loss and strategy-loss limits have not been breached.
8. Portfolio and sector exposure remain within limits.
9. Available funds and margin are sufficient.
10. Stop price and position size are valid.
11. Order rate and slippage limits are satisfied.
12. Manual approval exists when required.

## 26. Implement multi-attempt entry and time decay

Each candidate must have:

```text
created_at
expires_at
maximum attempts
acceptable entry range
maximum slippage
current score
```

Example time-decay policy:

```text
At signal time: score 91
After 5 minutes: score 87
After 10 minutes: score 81
After 15 minutes: expire and reject
```

A simple approach is:

```text
decayed_score = original_score - decay_points_per_minute * age_minutes
```

Do not chase price outside the approved entry range. Cancel remaining attempts if the signal expires, data becomes stale, the stop becomes invalid, or portfolio risk changes.

## 27. Build the execution state machine

Use explicit states:

```text
PROPOSED
RISK_APPROVED
MANUALLY_APPROVED
ORDER_REQUESTED
OPEN
PARTIALLY_FILLED
FILLED
POSITION_OPEN
EXIT_REQUESTED
CLOSED
REJECTED
CANCELLED
EXPIRED
BROKER_TIMEOUT
UNKNOWN
```

Requirements:

- Generate a unique `client_order_id` for idempotency.
- Never interpret a successful API response as a fill.
- Consume order updates and reconcile with periodic REST polling.
- Block duplicate submissions when an outcome is unknown.
- Reconcile orders, fills, and positions after every restart.
- Persist raw broker acknowledgements for audit and debugging.

## 28. Build PaperBroker first

Because paper fills are simulated, use conservative assumptions.

`PaperBroker` should implement the same methods as `ZerodhaBroker` and support:

- Market, limit, and stop orders used by your strategy.
- Configurable spread and slippage.
- Partial fills.
- Rejections.
- Delayed fills.
- Transaction charges.
- End-of-day position and P&L reconciliation.

Run paper trading through normal live market hours for at least four to eight weeks. Include reconnect tests, VM restarts, stale feeds, rejected orders, duplicate events, and database outages.

## 29. Add kill switches

Implement all of these before live trading:

```text
MAX_DAILY_LOSS
MAX_STRATEGY_LOSS
MAX_POSITION_SIZE
MAX_TOTAL_EXPOSURE
MAX_SECTOR_EXPOSURE
MAX_ORDER_RATE
STALE_MARKET_DATA
BROKER_DISCONNECTED
DATABASE_UNAVAILABLE
PRICE_DEVIATION
DUPLICATE_ORDER
UNRECONCILED_POSITION
```

Use both configuration and operational controls:

```text
TRADING_ENABLED=false
BROKER_MODE=paper
```

The global kill switch must stop new entries while still permitting risk-reducing exits, subject to explicit implementation and testing.

## 30. Build monitoring and alerts

Dashboard pages:

```text
System health
Market feed
Candidates
Signals
Orders
Positions
P&L
Risk events
Agent activity
MLflow runs
```

Track:

- WebSocket status and reconnect count.
- Last tick per active instrument.
- Redis stream lag.
- Database latency and disk usage.
- Candidate and signal counts.
- Order state and reconciliation differences.
- Gross and net exposure.
- Realised and unrealised P&L.
- Daily drawdown and active kill switches.

Send alerts for:

```text
WebSocket disconnected
Market data stale
Order submitted, rejected, cancelled, or unknown
Partial fill outstanding
Position mismatch
Stop triggered
Daily loss limit reached
Database or Redis unavailable
Disk usage above threshold
```

## 31. Test the platform

### Unit tests

- Candle construction.
- Indicator calculations.
- VCP scoring.
- DCF calculations and validation.
- Position sizing.
- Time decay.
- Risk rules.
- State transitions.

### Integration tests

- WebSocket event to Redis.
- Redis event to PostgreSQL.
- Signal to risk decision.
- Approved order to PaperBroker.
- Broker update to order state.
- Restart and reconciliation.

### Failure-injection tests

- Disconnect WebSocket for five minutes.
- Stop PostgreSQL.
- Stop Redis.
- Restart the VM mid-session.
- Duplicate the same signal.
- Delay an order acknowledgement.
- Send out-of-order ticks.
- Simulate a partial fill and rejected hedge leg.

The system must fail closed for new risk: if data, broker state, or portfolio state is uncertain, no new position should be opened.

## 32. Deployment sequence

Run infrastructure:

```bash
cd ~/trading-platform
docker compose build
docker compose up -d postgres redis mlflow
docker compose ps
```

Verify services:

```bash
docker compose logs --tail=100 postgres
docker compose logs --tail=100 redis
docker compose logs --tail=100 mlflow
```

Then deploy in this order:

1. Instrument synchronisation.
2. Historical backfill.
3. Market-data ingestion.
4. Candle builder.
5. Feature engine.
6. VCP scanner.
7. Backtester and MLflow.
8. PaperBroker.
9. Risk engine.
10. Execution state machine.
11. Dashboard and alerts.
12. Read-only research agents.
13. Manual-approval order workflow.
14. Small controlled live trading.

## 33. Production hardening

Before live use:

- Move secrets to Azure Key Vault.
- Use Azure Database for PostgreSQL Flexible Server with automated backups.
- Store MLflow artifacts in Azure Blob Storage.
- Put Streamlit and MLflow behind an authenticated HTTPS reverse proxy or private network.
- Enable Azure Monitor and VM diagnostics.
- Configure database backup restoration tests.
- Set log rotation and tick-data retention.
- Pin Python and container dependency versions.
- Scan images and dependencies for vulnerabilities.
- Restrict service identities and network access.
- Document incident response and manual position-closing procedures.

## 34. India-first delivery plan

### Weeks 1-2: data foundation

- Azure VM, Docker, PostgreSQL, and Redis.
- Kite authentication and instrument synchronisation.
- WebSocket ingestion, reconnection, raw ticks, and one-minute candles.
- Historical backfill and data-quality checks.

**Exit criterion:** a full week of reliable market data with detected and reconciled gaps.

### Weeks 3-4: research scanner

- Feature engine.
- Moving-average structure and VCP scoring.
- Ranked candidates.
- Streamlit dashboard.

**Exit criterion:** repeatable daily candidate reports with explainable component scores.

### Weeks 5-6: fundamentals and AI research

- Licensed fundamental feed.
- Point-in-time data model.
- DCF engine and sensitivity analysis.
- Read-only Agentic AI workflow using Kite MCP.

**Exit criterion:** the agent explains deterministic outputs and includes data timestamps and assumptions.

### Weeks 7-8: backtesting and MLflow

- Event-driven backtester.
- Realistic charges and slippage.
- Walk-forward evaluation.
- MLflow experiment comparison.

**Exit criterion:** stable positive out-of-sample results under conservative assumptions, with acceptable drawdown and no obvious leakage.

### Weeks 9-10: paper execution

- PaperBroker.
- Risk engine.
- Entry/exit state machine.
- Reconciliation, monitoring, and alerts.

**Exit criterion:** four to eight weeks of paper operation is recommended before unrestricted live execution.

### Weeks 11-12 and later: controlled live use

- Begin with very small position sizes.
- Keep manual approval enabled.
- Limit strategies and instruments.
- Review every order, fill, discrepancy, and risk event.
- Increase automation only after operational reliability is demonstrated.

## 35. Add US markets later

Once the India implementation is stable, add adapters rather than duplicating the platform:

```text
Broker
├── ZerodhaBroker
└── InteractiveBrokersBroker

MarketDataProvider
├── KiteMarketDataProvider
└── IBKRMarketDataProvider
```

Keep PostgreSQL, the feature engine, scanners, risk engine, MLflow, agents, and portfolio services common. Add exchange calendars, currencies, taxation/fees, corporate actions, and market-specific order semantics explicitly.

## 36. Go-live checklist

- [ ] `BROKER_MODE=paper` has passed the observation period.
- [ ] `TRADING_ENABLED` defaults to false after restart.
- [ ] Broker login/token procedure is documented.
- [ ] Data freshness blocks new trades.
- [ ] Duplicate orders are prevented with idempotency keys.
- [ ] Broker orders, fills, and positions reconcile after restarts.
- [ ] Charges and slippage are included in evaluation.
- [ ] Daily loss and exposure limits are tested.
- [ ] The global kill switch is tested.
- [ ] Manual approval is enabled for initial live trading.
- [ ] Alerts reach the operator.
- [ ] Database backup restoration has been tested.
- [ ] AI tools cannot override risk controls.
- [ ] Write-capable MCP tools are isolated and audited.
- [ ] Regulatory, broker, exchange, and data-licensing obligations have been reviewed.

## 37. Definition of done for version 1

Version 1 is complete when it can:

1. Ingest and recover Indian market data reliably.
2. Persist instruments, ticks, candles, features, candidates, orders, fills, and positions.
3. Rank NIFTY 200/F&O positional candidates using a versioned VCP/MA method.
4. Backtest the same strategy contract used by live services.
5. Record reproducible runs in MLflow.
6. Produce AI-assisted research through read-only, structured tools.
7. Route candidates through deterministic risk controls.
8. Execute only through PaperBroker by default.
9. Reconcile all state after failures and restarts.
10. Support manual approval and small controlled live orders only after the paper-trading gate is satisfied.

---

## Final operating principle

Use the LLM and MCP layer for orchestration, research synthesis, and explanation. Use deterministic code for data quality, indicators, DCF, strategy rules, position sizing, risk limits, order state, and execution permissions. If market data, broker state, or portfolio state is uncertain, the platform must block new risk.
