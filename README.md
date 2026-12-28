# AI Trading Arena

Five bots each start with $1,000 of fake money and trade BTC, ETH and SOL at real Coinbase prices. Nothing here can place a real trade.

| Bot | What it does |
|---|---|
| Momentum | Holds a coin while its 48-hour average is above its 168-hour average |
| Mean Reversion | Buys a coin 2 standard deviations below its 72-hour average, sells when it recovers |
| GPT / Grok | Get the same market data every 6 hours and pick their own weights |
| Buy and Hold | Buys all three on day one and never sells |

## Setup

1. Put these files in a **public** repo. The workflow must sit at `.github/workflows/arena.yml`.
2. **Settings > Pages**: deploy from a branch, `main`, `/ (root)`.
3. **AI bots:** under **Settings > Secrets and variables > Actions**, add `OPENAI_API_KEY` and `XAI_API_KEY`. Never put a key in a file. Set a monthly spending limit with each provider. The contest waits until both keys are in, so all five bots start together.
4. **Actions > Trading Arena > Run workflow**: run `backtest`, then `trade`. After that it runs by itself.

## Rules every bot follows

- 0.90% fee plus 0.05% slippage on every trade
- No borrowing and no shorting
- At most 6 trades in 24 hours
- AI bots: at most 40% in one coin

Change any of these in `config.json`, then run `reset` so results stay comparable.

## Files

- `arena.py`: the bots, the simulated broker and the backtest
- `index.html`: the dashboard
- `data/state.json`, `data/trades.csv`: results, saved after each round

## Good to know

- The Arena Clock workflow starts a round every hour. It should always show as running in the Actions tab. To stop the contest, disable it there and cancel the running one.
- The page warns you after 12 hours without a round.
- GPT and Grok are left out of the backtest. They may already know how past prices turned out.
- 90 days is too short to tell skill from luck. Check the ranges next to each Sharpe ratio.
