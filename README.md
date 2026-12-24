# Algo trading platform

Backtesting, market scanning, Telegram alerts and **paper trading** for Indian and US stocks. It runs on your own
computer.

> **Paper trading only.** This project places no real-money orders. It is not investment advice, and **no strategy in it
> has been shown to make money**. If you change it to trade real money, you do so at your own risk.

## What it does

- **Backtests** trading rules after costs and slippage, including walk-forward tests and stock lists that show what was
  actually tradable at the time.
- **Checks for luck.** Every backtest counts how many ideas were tried, because the best of many looks good by chance.
- **Scans** the market daily for setups, and during market hours for unusually active stocks.
- **Paper trades** with position sizing, risk limits and a kill switch. A new installation starts with trading off.
- **Sends alerts** to Telegram, where you can also approve or reject paper trades.
- **Runs by itself** on a schedule, for as long as your computer is on and awake.

| Market | Prices | Paper trades |
|---|---|---|
| India | Zerodha Kite Connect | simulated on your computer |
| US | Moomoo and Tiingo | Moomoo paper account, or simulated |

## Get started

You need Python 3.12 or 3.13, Docker, and an account with a supported broker. It has been tested on macOS. Linux should
work but hasn't been tested. Windows needs WSL2.

- **With Claude Code:** open this folder and say "set this up for me".
- **By hand:** follow [SETUP.md](SETUP.md).

Data services may charge fees, and their terms apply to you.

## Use another broker

The Indian price source is one setting, `INDIA_BROKER`. Kite is the only one included, but you can add another by writing
one file. The US side needs more changes. See "Connect another broker" in [CLAUDE.md](CLAUDE.md).

## What the tests found

43 idea and market combinations have been tested so far, and none is validated. The main results:

| Idea | Result after costs |
|---|---|
| Breakouts from tightening price ranges (VCP), Indian stocks | 1.8% a year, against 13.6% for the NIFTY 50 |
| Momentum and low-volatility portfolios | Missed their pass marks. The best one also failed its final check on unseen data |
| Holding stocks after strong results | Smoother than owning the whole list equally, but a lower return: 13.4% against 18.1% a year |
| Intraday indicator scores (VWAP, EMA, RSI and others) | Lost money in every version |
| Index futures, intraday and overnight | Lost money |
| Opening breakouts in unusually active stocks | Slightly positive, but too small to rule out luck. Paper-traded for one day, then removed |

The two yearly comparisons cover January 2021 to November 2025. The rules and pass marks for the research rounds are in
`config/research_*.yml`, and every idea tried is counted in [config/ideas_tested.yml](config/ideas_tested.yml).

## Find your way around

| Folder | What's inside |
|---|---|
| `services/` | backtests, scanners, paper trading, alerts and the scheduler |
| `shared/broker/` | broker connections |
| `config/` | strategies, costs, risk limits and research rules |
| `sql/` | database tables |
| `tests/` | automated tests |

[README_Algo_Trading_Platform.md](README_Algo_Trading_Platform.md) is the original design document. Parts of it, such as
the Azure server and live trading, describe plans that were not built.

## Licence

[MIT](LICENSE). The software comes with no warranty.
