# Autotrader

A small automated trading system: strategies, a backtester, a paper-trading runner with hard risk limits, and a dashboard.

**Paper trading only.** `MODE=live` is refused in this version and the Alpaca adapter is hard-wired to the paper endpoint. Nothing here is investment advice, the bundled strategies are textbook examples, and most automated retail strategies lose money after costs. Treat a good backtest as a reason to paper trade, not as evidence of profit.

## Start

```bash
./scripts/init-env.sh          # creates .env with a random dashboard token and database password
docker compose up -d --build
```

Open http://localhost:8080 and sign in with the `DASHBOARD_TOKEN` value from `.env`.

To trade on paper, create a free paper account at https://alpaca.markets, put the **paper** API key and secret in `.env` (`ALPACA_PAPER_KEY`, `ALPACA_PAPER_SECRET`), then `docker compose up -d` again. Until then the runner idles.

## Backtest

```bash
# No keys needed: random-walk prices, only proves the software works
docker compose run --rm runner python -m autotrader.backtest --source synthetic --strategy ma_trend

# Real history (needs Alpaca keys)
docker compose run --rm runner python -m autotrader.backtest --strategy ma_trend --start 2016-01-01
docker compose run --rm runner python -m autotrader.backtest --help
```

Reports are saved and appear under **Backtests** in the dashboard. Each report shows the strategy against simply holding the benchmark, and splits the period into in-sample and out-of-sample; a strategy that only works in-sample was fitted to the past.

Orders are decided on one day's close and filled at the next day's open with slippage, so a backtest cannot use a price it would not have known.

## How it trades

Once per trading day, after `RUN_AFTER_NY` New York time, the runner:

1. reads the account and positions from the broker,
2. loads completed daily bars (today's partial bar is dropped),
3. asks the strategy for target weights and turns them into orders,
4. passes every order through the risk guard,
5. places sells, waits for them to fill, then places buys.

Order ids are derived from date, strategy, symbol and side, so a restart or retry can never place the same order twice.

## Risk limits (`.env`)

| Setting | Meaning |
|---|---|
| `MAX_POSITION_PCT` | largest single position, as a fraction of account value |
| `MAX_GROSS_EXPOSURE_PCT` | most of the account that may be invested |
| `MAX_DAILY_LOSS_PCT` | loss since the previous close that pauses trading |
| `MAX_DRAWDOWN_PCT` | fall from the account's peak that pauses trading |
| `MAX_ORDERS_PER_DAY` | order cap per day |
| `SYMBOLS` | the only symbols that may be traded |

A pause holds existing positions, places no orders, and stays until you press **Resume**. The **Kill switch** (dashboard button, or `KILL_SWITCH=1`) also cancels open orders. Neither sells your positions. No shorting, margin or options.

Alerts go to the dashboard's Activity list, and to Telegram if `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` are set.

## Layout

```
engine/autotrader/
  core/         Broker interface, order sizing
  brokers/      simulated (backtests, tests) and alpaca_paper
  data/         CSV, synthetic and cached bar sources
  strategies/   Strategy interface and the examples; add yours to STRATEGIES in library.py
  risk/         the guard every order passes through
  backtest/     engine and CLI
  runner/       the trading loop
  api/          FastAPI for the dashboard (reads the database, never the broker)
web/            React dashboard
```

The same `Strategy` code runs in the backtest and in the runner; only the broker differs.

## Tests

```bash
docker compose run --rm runner pytest -q
```

## Before anything is exposed or goes live

- The dashboard is bound to `127.0.0.1`. Put it behind TLS and a reverse proxy before reaching it from elsewhere.
- Live trading needs a new broker adapter (Interactive Brokers for EU residents), a long enough paper record, and a look at how trades are taxed where you live.
