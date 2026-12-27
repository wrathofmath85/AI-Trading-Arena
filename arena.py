"""AI Trading Arena: five bots, fake money, real prices.

This program cannot place real trades. It only reads public prices and writes
to files in the data/ folder.

  python arena.py trade              one round for every bot (GitHub runs this hourly)
  python arena.py backtest --days 365   replay the math bots over past prices
  python arena.py reset              wipe results and start over
"""
import argparse
import csv
import json
import math
import os
import statistics
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
STATE = DATA / "state.json"
TRADES = DATA / "trades.csv"
BACKTEST = DATA / "backtest.json"
CFG = json.loads((ROOT / "config.json").read_text())
HOUR = 3600

BOTS = [("momentum", "Momentum"), ("reversion", "Mean Reversion"), ("gpt", "GPT"),
        ("grok", "Grok"), ("hold", "Buy and Hold")]
AI = {"gpt": ("OPENAI_API_KEY", "https://api.openai.com/v1/chat/completions", "gpt_model"),
      "grok": ("XAI_API_KEY", "https://api.x.ai/v1/chat/completions", "grok_model")}


# ---------- market data ----------
def http_json(url, body=None, headers=None, tries=3, timeout=90):
    data = json.dumps(body).encode() if body is not None else None
    h = {"User-Agent": "ai-trading-arena", "Content-Type": "application/json", **(headers or {})}
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data, h), timeout=timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504) or attempt == tries - 1:
                raise RuntimeError(f"HTTP {e.code}: {e.read()[:200].decode(errors='replace')}") from None
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt == tries - 1:
                raise RuntimeError(f"network error: {e}") from None
        time.sleep(2 ** (attempt + 1))


def fetch_candles(coin, start, end):
    """Hourly candles as {hour_timestamp: (open, close)}. Coinbase allows 300 per request."""
    out = {}
    while start <= end:
        stop = min(start + 299 * HOUR, end)
        iso = [datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") for t in (start, stop)]
        rows = http_json(f"https://api.exchange.coinbase.com/products/{coin}-USD/candles"
                         f"?granularity={HOUR}&start={iso[0]}&end={iso[1]}")
        for ts, _low, _high, opened, close, _vol in rows:
            out[int(ts)] = (float(opened), float(close))
        start = stop + HOUR
        time.sleep(0.15)
    return out


def fill_gaps(candles, hours):
    """Coinbase skips hours with no trades; carry the last close forward."""
    out, last = [], None
    for h in hours:
        if h in candles:
            last = candles[h]
        elif last:
            last = (last[1], last[1])
        out.append(last)
    if out[0] is None:
        raise RuntimeError("price history is missing its first hour")
    return out


# ---------- the simulated broker ----------
def new_bot():
    return {"cash": float(CFG["starting_cash"]), "positions": {}, "trades": 0, "closed": 0, "wins": 0,
            "fees": 0.0, "status": "waiting", "note": "Has not run yet", "last_decision": 0, "trade_times": []}


def equity(bot, prices):
    return bot["cash"] + sum(p["qty"] * prices[c] for c, p in bot["positions"].items())


def weights_of(bot, prices):
    total = equity(bot, prices)
    return {c: bot["positions"].get(c, {"qty": 0})["qty"] * prices[c] / total for c in prices}


def rebalance(name, bot, target, prices, now):
    """Move a bot toward its target weights. Sells first, then buys. Never borrows or shorts."""
    fee, slip, log = CFG["fee_rate"], CFG["slippage_rate"], []
    bot["trade_times"] = [t for t in bot["trade_times"] if t > now - 86400]
    total, current = equity(bot, prices), weights_of(bot, prices)
    orders = []
    for c in prices:
        want, have = target.get(c, 0.0), current[c]
        delta = (want - have) * total
        closing = want == 0 and have > 0
        if closing or (abs(delta) >= CFG["min_trade_usd"] and abs(want - have) >= CFG["rebalance_band"]):
            orders.append((delta, c, closing))
    for delta, c, closing in sorted(orders):
        if len(bot["trade_times"]) >= CFG["max_trades_per_day"]:
            break
        pnl = None
        if delta < 0:
            pos, px = bot["positions"][c], prices[c] * (1 - slip)
            qty = pos["qty"] if closing else min(pos["qty"], -delta / prices[c])
            gross = qty * px
            cost = pos["cost"] * qty / pos["qty"]
            paid = gross * fee
            pnl = gross - paid - cost
            bot["cash"] += gross - paid
            pos["cost"] -= cost
            pos["qty"] -= qty
            if closing or pos["qty"] <= 1e-12:
                del bot["positions"][c]
            bot["closed"] += 1
            bot["wins"] += pnl > 0
        else:
            px = prices[c] * (1 + slip)
            gross = min(delta, bot["cash"] / (1 + fee))
            if gross < CFG["min_trade_usd"]:
                continue
            qty, paid = gross / px, gross * fee
            pos = bot["positions"].setdefault(c, {"qty": 0.0, "cost": 0.0})
            pos["qty"] += qty
            pos["cost"] += gross + paid
            bot["cash"] = max(0.0, bot["cash"] - gross - paid)
        bot["fees"] += paid
        bot["trades"] += 1
        bot["trade_times"].append(now)
        log.append({"t": now, "bot": name, "side": "SELL" if delta < 0 else "BUY", "coin": c, "qty": round(qty, 8),
                    "price": round(px, 4), "usd": round(gross, 2), "fee": round(paid, 2),
                    "pnl": None if pnl is None else round(pnl, 2), "why": bot["note"]})
    return log


# ---------- strategies: closing prices in, target weights out ----------
def ema(values, span):
    k, e = 2 / (span + 1), values[0]
    for v in values[1:]:
        e += k * (v - e)
    return e


def momentum(closes, held):
    p, target, notes = CFG["momentum"], {}, []
    for c, xs in closes.items():
        gap = ema(xs, p["fast_hours"]) / ema(xs, p["slow_hours"]) - 1
        # The band stops it flip-flopping (and paying fees) when the averages are close.
        on = gap > (-p["band"] if c in held else p["band"])
        target[c] = 1 / len(closes) if on else 0.0
        notes.append(f"{c} trend {gap:+.1%}")
    return target, ", ".join(notes)


def reversion(closes, held):
    p, target, notes = CFG["mean_reversion"], {}, []
    for c, xs in closes.items():
        w = xs[-p["window_hours"]:]
        sd = statistics.pstdev(w)
        z = (w[-1] - statistics.fmean(w)) / sd if sd else 0.0
        on = z < p["exit_z"] if c in held else z <= p["enter_z"]
        target[c] = 1 / len(closes) if on else 0.0
        notes.append(f"{c} z={z:+.1f}")
    return target, ", ".join(notes)


def clean_weights(raw):
    """Risk limits. Whatever an AI replies, it cannot get past these."""
    if not isinstance(raw, dict):
        raise ValueError("reply had no weights")
    out = {}
    for c in CFG["coins"]:
        w = float(raw.get(c, 0))
        if not math.isfinite(w):
            raise ValueError("reply had a weight that is not a number")
        out[c] = min(max(w, 0.0), CFG["max_weight_per_coin"])
    total = sum(out.values())
    return {c: w / total for c, w in out.items()} if total > 1 else out


def ask_ai(name, key, closes, bot, prices):
    _, url, model = AI[name]
    market = {}
    for c, xs in closes.items():
        rets = [b / a - 1 for a, b in zip(xs[-168:], xs[-167:])]
        market[c] = {"price": round(xs[-1], 2),
                     "return_pct": {f"{h}h": round(100 * (xs[-1] / xs[-1 - h] - 1), 2) for h in (6, 24, 72, 168)},
                     "daily_volatility_pct": round(100 * statistics.pstdev(rets) * math.sqrt(24), 2),
                     "pct_below_10d_high": round(100 * (1 - xs[-1] / max(xs[-240:])), 2),
                     "last_24_hourly_closes": [round(x, 2) for x in xs[-24:]]}
    system = (
        "You manage a simulated crypto portfolio in a paper-trading contest. No real money is involved. "
        "Goal: highest risk-adjusted return after costs over 90 days. "
        f"Every trade costs about {CFG['fee_rate'] + CFG['slippage_rate']:.2%} each way, so trade only when the "
        "expected gain clearly beats the cost; keeping current weights is often best. Long only. "
        f"At most {CFG['max_weight_per_coin']:.0%} per coin; weights sum to at most 1 and the rest stays in cash. "
        'Reply with JSON only: {"weights": {' + ", ".join(f'"{c}": 0.0' for c in closes) +
        '}, "reason": "one short sentence"}')
    user = {"market": market, "equity_usd": round(equity(bot, prices), 2),
            "current_weights": {c: round(w, 3) for c, w in weights_of(bot, prices).items()}}
    reply = http_json(url, {"model": CFG[model], "response_format": {"type": "json_object"},
                            "messages": [{"role": "system", "content": system},
                                         {"role": "user", "content": json.dumps(user)}]},
                      {"Authorization": f"Bearer {key}"})
    text = reply["choices"][0]["message"]["content"]
    ans = json.loads(text[text.index("{"):text.rindex("}") + 1])
    return clean_weights(ans.get("weights")), str(ans.get("reason", ""))[:240]


# ---------- one round ----------
def play(state, closes, prices, now, ask=ask_ai):
    log = []
    for name, _ in BOTS:
        bot = state["bots"][name]
        if name == "hold":
            bot["status"], bot["note"] = "active", "Bought equal amounts at the start and never sells"
            if not bot["trades"]:
                log += rebalance(name, bot, {c: 1 / len(prices) for c in prices}, prices, now)
        elif name in AI:
            key = os.environ.get(AI[name][0], "").strip()
            if not key:
                bot["status"], bot["note"] = "benched", f"Sitting out until {AI[name][0]} is added"
                continue
            # 5 minutes of slack, because GitHub's hourly timer drifts.
            if now - bot["last_decision"] < CFG["ai_every_hours"] * HOUR - 300:
                continue
            try:
                target, bot["note"] = ask(name, key, closes, bot, prices)
                bot["status"], bot["last_decision"] = "active", now
                log += rebalance(name, bot, target, prices, now)
            except Exception as e:  # one bot's bad reply must not stop the others
                bot["status"] = "error"
                bot["note"] = f"No decision, kept its positions. {type(e).__name__}: {e}".replace(key, "***")[:240]
        else:
            rule = momentum if name == "momentum" else reversion
            target, bot["note"] = rule(closes, bot["positions"])
            bot["status"] = "active"
            log += rebalance(name, bot, target, prices, now)
    state["prices"], state["updated"] = prices, now
    state["history"].append([now] + [round(equity(state["bots"][n], prices), 2) for n, _ in BOTS])
    state["trades"] = (state["trades"] + log)[-200:]
    return log


def new_state(now):
    return {"started": now, "updated": 0, "order": [n for n, _ in BOTS], "names": dict(BOTS), "config": CFG,
            "bots": {n: new_bot() for n, _ in BOTS}, "prices": {}, "history": [], "trades": []}


def save(path, obj):
    DATA.mkdir(exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, separators=(",", ":")))
    tmp.replace(path)


def trade():
    now = int(time.time())
    if not STATE.exists():
        missing = [AI[n][0] for n in AI if not os.environ.get(AI[n][0], "").strip()]
        if missing:
            print(f"The contest has not started. Waiting for these GitHub secrets: {', '.join(missing)}")
            return
    this_hour = now - now % HOUR
    hours = list(range(this_hour - 299 * HOUR, this_hour + 1, HOUR))
    closes, prices = {}, {}
    for c in CFG["coins"]:
        candles = fetch_candles(c, hours[0], hours[-1])
        if not candles or max(candles) < this_hour - 2 * HOUR:
            raise SystemExit(f"{c} prices are stale, so nobody trades this round.")
        # Signals use finished hours only. Trades fill at the newest price.
        start = min(candles)
        filled = fill_gaps(candles, [h for h in hours if h >= start])
        closes[c] = [x[1] for x in filled[:-1]]
        prices[c] = filled[-1][1]
        if len(closes[c]) < 250:
            raise SystemExit(f"Not enough {c} price history, so nobody trades this round.")
    state = json.loads(STATE.read_text()) if STATE.exists() else new_state(now)
    if set(state["config"]["coins"]) != set(CFG["coins"]) or state["order"] != [n for n, _ in BOTS]:
        raise SystemExit("The coins or bots changed. Run a reset first.")
    state["config"] = CFG
    log = play(state, closes, prices, now)
    save(STATE, state)
    if log:
        is_new = not TRADES.exists()
        with TRADES.open("a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(log[0]))
            if is_new:
                w.writeheader()
            w.writerows(log)
    for n, label in BOTS:
        b = state["bots"][n]
        print(f"{label:15} ${equity(b, prices):9.2f}  {b['status']:8} {b['note']}")


# ---------- backtest ----------
def run_backtest(series, hours, warmup=299):
    """series = {coin: [(open, close), ...]}. Decide on finished hours, fill at the next hour's open."""
    names = ["momentum", "reversion", "hold"]
    bots, hist, count = {n: new_bot() for n in names}, [], 0
    for i in range(warmup, len(hours)):
        now, prices = hours[i], {c: s[i][0] for c, s in series.items()}
        closes = {c: [x[1] for x in s[i - warmup:i]] for c, s in series.items()}
        for n in names:
            bot = bots[n]
            if n == "hold":
                if not bot["trades"]:
                    rebalance(n, bot, {c: 1 / len(prices) for c in prices}, prices, now)
            else:
                target, _ = (momentum if n == "momentum" else reversion)(closes, bot["positions"])
                rebalance(n, bot, target, prices, now)
        if count % 24 == 0 or i == len(hours) - 1:
            hist.append([now] + [round(equity(bots[n], prices), 2) for n in names])
        count += 1
    return {"order": names, "names": {n: dict(BOTS)[n] for n in names}, "history": hist,
            "bots": {n: {k: bots[n][k] for k in ("trades", "closed", "wins", "fees")} for n in names}}


def backtest(days):
    end = int(time.time()) // HOUR * HOUR - HOUR
    hours = list(range(end - (days * 24 + 299) * HOUR, end + 1, HOUR))
    raw = {c: fetch_candles(c, hours[0], end) for c in CFG["coins"]}
    start = max(min(x) for x in raw.values())
    hours = [h for h in hours if h >= start]
    result = run_backtest({c: fill_gaps(x, hours) for c, x in raw.items()}, hours)
    result["config"] = CFG
    save(BACKTEST, result)
    for n, v in zip(result["order"], result["history"][-1][1:]):
        b = result["bots"][n]
        print(f"{result['names'][n]:15} ${v:9.2f}  {b['trades']} trades, ${b['fees']:.2f} in fees")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["trade", "backtest", "reset"])
    ap.add_argument("--days", type=int, default=365)
    a = ap.parse_args()
    if a.action == "trade":
        trade()
    elif a.action == "backtest":
        backtest(max(30, min(a.days, 1500)))
    else:
        for p in (STATE, TRADES):
            p.unlink(missing_ok=True)
        print("Wiped. The next trade run starts everyone at the opening balance.")
