# Autotrader

A small automated trading system: strategies, a backtester, a paper-trading runner with hard risk limits, and a dashboard.

**Paper trading only.** `MODE=live` is refused in this version and the Alpaca adapter is hard-wired to the paper endpoint. Nothing here is investment advice, the bundled strategies are textbook examples, and most automated retail strategies lose money after costs. Treat a good backtest as a reason to paper trade, not as evidence of profit.

## Start

```bash
./scripts/init-env.sh          # creates .env and prints the one-time setup key
docker compose up -d --build
```

Open http://localhost:8080. The first visit asks for the **setup key** and creates the administrator account; after that the setup page is locked for good and everyone signs in with email and password.

After signing in, every account (the admin's too) is asked to **connect its own Alpaca paper account**: the page walks through creating the keys, checks them against Alpaca, and stores them encrypted. Nothing else is available until that is done. Nothing is traded until a strategy is given a share of the connection's budget.

Then, in the dashboard:

- **Connections**: set each connection's budget, check or replace its keys, add another exchange account.
- **Strategies**: add strategies, give each a share of the budget, choose its symbols and parameters, tighten its risk limits, pause, stop, wind down or remove it.
- **Dashboard**: account value, budget, each strategy's value and profit, holdings by strategy, orders, and the pause and kill switches.
- **Activity log**: everything that was done or decided.

The Alpaca keys in `.env` (`ALPACA_PAPER_KEY`, `ALPACA_PAPER_SECRET`) are used by the command-line backtester and by the one-time import below.

## Accounts

- **Users** are added by invitation only: the admin creates an invite link under **Users** and sends it to the person, who chooses a password. Links work once and expire after `INVITE_DAYS` (7).
- Passwords are stored as Argon2 hashes. Sessions are httpOnly cookies; only a hash of each is stored. Repeated failed sign-ins are refused for 15 minutes.
- The admin can disable an account, which signs it out immediately.
- **Activity log**: every sign-in, failed sign-in, invite, account, connection, budget and strategy change is recorded and cannot be edited. Users see their own entries; the admin sees everyone's.

Upgrading an older install: run `./scripts/init-env.sh` again (it adds the new keys to your existing `.env`) and `docker compose up -d --build`. The database is migrated automatically and existing orders and history are kept. `DASHBOARD_TOKEN` is no longer used.

**Importing the earlier paper account.** If `.env` still holds the paper keys the single-account version traded with, the admin's first screen offers to import it: the account becomes the admin's first connection, running the same strategy (`STRATEGY`, `SYMBOLS`) on 100% of the budget, with its past orders, holdings and value history attached. Trading carries on from there; a day the old version already traded is not traded twice. Do this before a market session rather than during one.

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

One runner process serves every user. Each pass it visits every exchange connection; a connection that is offline, failing, paused or killed never holds up the others.

- A **connection** is one user's account at one exchange, with a **budget** in that exchange's currency: the most the strategies may use there. It can never be set above what the account holds.
- A **strategy** runs on a share of that budget (shares total at most 100%). Each strategy keeps its own book, built from its own fills: its positions, cash and profit are separate even when two strategies hold the same symbol in the one exchange account. Its targets are sized on its own slice, never on the whole account.

Once per trading day per strategy, after `RUN_AFTER_NY` New York time, the runner:

1. reads the account from the exchange and checks it against the strategies' books (see below),
2. loads completed daily bars (today's partial bar is dropped),
3. asks the strategy for target weights and turns them into orders for its slice,
4. passes every order through the risk guard, and refuses buys the slice or the account cannot pay for,
5. places sells, waits for them to fill, then places buys.

Order ids are derived from date, strategy instance, symbol and side, so a restart or retry can never place the same order twice. If the connection drops before any order was sent, the rebalance is retried on the next pass.

**Reconciliation.** If the strategies' books ever add up to more of a symbol than the exchange account holds (someone sold in the Alpaca app, say), that connection is paused and the mismatch is logged. Holding extra at the exchange is fine: it is simply not ours.

## Understanding a strategy

On the **Strategies** page each strategy has a "How it works, and why it holds what it holds" section. It gives the rule in plain words, what each setting does and why it starts at the value it does, and the latest decision symbol by symbol (for example "Last close 510.94 is 8.7% above its 50-day average of 469.89, so it is held"). The same reasons are stored with every decision in the activity log. The settings, the share of the budget, the symbols and the risk limits are all changed with **Edit**.

## Trading every hour

On an exchange that never closes (Alpaca crypto), a strategy can be set to trade **every hour** instead of once a day: choose it under "How often it trades" when adding or editing the strategy. It then decides a couple of minutes after each hour on hourly prices, and every length in its settings counts hours instead of days. An hourly strategy may place up to 24 times the daily order limit. Stock exchanges stay once a day.

Test it on past prices first. With a 0.25% fee on every trade, the bundled strategies lost heavily when run hourly on a year of real crypto prices, where the same rules run daily did not.

## Testing a strategy on past prices

The form for adding or editing a strategy has a **Test on past prices** button. It runs the settings in the form, including the profit, loss and time rules, on up to ten years of the exchange's real daily prices, and shows the result beside simply holding the same symbols: end value, yearly growth, worst fall, a chart, and how many trades it took. Any signed-in user can use it on their own connections; nothing is saved or traded, and each run is noted in the activity log. Past prices are not a forecast.

## Taking profit and cutting losses

Any strategy can have optional exit rules, set under **Edit → Taking profit and cutting losses**: a profit target, a stop-loss, a longest holding time, and a number of days to stay out of a symbol after one of them sells it. They are measured from what each holding cost and checked once a day against the latest close, so a sale happens the day after the price passes the level and can be at a different price. Every sale by a rule is explained in the strategy's latest decision and in the activity log.

Try them in a backtest before relying on them; a small profit target often lowers the result, because it caps the wins and not the losses:

```bash
docker compose run --rm api python -m autotrader.backtest --strategy mean_reversion \
  --take-profit 0.02 --stop-loss 0.04 --max-hold-days 10 --rebuy-wait-days 3
```

## Exchanges

| Exchange | Trades | When |
|---|---|---|
| Alpaca (paper trading) | US stocks and ETFs | once per market session, after `RUN_AFTER_NY` New York time |
| Alpaca crypto (paper trading) | pairs priced in US dollars, such as BTC/USD | every day including weekends, at 00:15 UTC, once the day's bar has closed |

The two are the stock side and the crypto side of the **same** Alpaca paper account, so they use the same key and secret and share its cash. Connect each one separately (**Connections → Add connection**); their budgets together cannot be more than the account holds, and each sees and cancels only its own kind of order and holding.

Crypto differs in two ways the system handles for you. Fees: Alpaca takes its fee on a purchase out of the coins bought, so the account ends up holding slightly less than the order filled; when the gap is under 1% it is booked to the strategy as a fee (and logged), and anything larger pauses the connection as a mismatch. On sales an estimated 0.25% is booked against the proceeds. Hours: there is no close, so the daily loss limit is measured from midnight UTC.

**Adding another exchange** takes one file: a `Broker`, a `BarSource` and an `ExchangeSpec` (name, currency, credential fields, opening hours or always open, setup steps) registered in `engine/autotrader/exchanges/`. See `exchanges/alpaca.py`. The onboarding page, storage, runner and API pick it up from the registry.

## Risk limits (`.env`)

| Setting | Meaning |
|---|---|
| `MAX_POSITION_PCT` | largest single position, as a fraction of account value |
| `MAX_GROSS_EXPOSURE_PCT` | most of the account that may be invested |
| `MAX_DAILY_LOSS_PCT` | loss since the previous close that pauses trading |
| `MAX_DRAWDOWN_PCT` | fall from the account's peak that pauses trading |
| `MAX_ORDERS_PER_DAY` | order cap per day |

These are the install's ceilings. Each strategy has its own copy of the limits, measured on its own slice, which its owner may tighten but not loosen past these. A strategy may trade only its own list of symbols.

- **Pause** (per strategy, or a whole connection) holds positions and places no orders until resumed. Loss limits pause the one strategy that hit them.
- **Kill switch** (per connection; the admin has one for everything; `KILL_SWITCH=1` in `.env`) also cancels open orders. Clearing it leaves trading paused until resumed.
- **Wind down** sells everything a strategy holds at its next rebalance, then stops it. A strategy or connection can only be removed once it holds nothing.

None of the switches sell positions except wind down. No shorting, margin or options.

## The activity log

Everything that is done or decided is written to one append-only log; there is no way to edit or delete an entry through the app. Each line is also printed by the containers as JSON (`docker compose logs`).

| Kind | What is recorded |
|---|---|
| Sign-ins and accounts | sign-in, failed sign-in, sign-out, invites, password changes, accounts disabled |
| Settings changes | connections, budgets, keys replaced (never the keys), strategies and their limits, with old and new values |
| Trading decisions | each rebalance: the bars used, prices, target weights, the orders wanted and every refusal with its reason |
| Orders and fills | each order sent, each change of status, each fill with quantity and price |
| Pauses and kill switches | every pause, resume, kill, automatic loss-limit pause and reconciliation failure |
| Calls to the exchange | every order, cancel, data download and key check with how long it took and how it ended; the routine polling of the account is summarised every 15 minutes (calls, failures, timings) instead of one line every 30 seconds |
| System | runner start, outages and recoveries, errors |

**Activity log** in the dashboard filters by kind, period, connection and text, shows the full detail of any entry, and **Export CSV** downloads everything matching the filters. Users see their own entries; the admin can also see one user's or everyone's. The **Admin** page shows every user's connections and strategies (read-only, never keys), whether the runner is alive, and the problems of the last 24 hours.

Risk events and fills also go to Telegram if `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` are set.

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
