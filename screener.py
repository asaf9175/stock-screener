"""Daily US stock screener (free data only). Criteria are documented in CLAUDE.md.

Usage:
    python screener.py                      # full NYSE + Nasdaq scan -> docs/results.json
    python screener.py --tickers AAPL MSFT  # evaluate every criterion for these tickers
"""
import argparse
import datetime as dt
import io
import json
import math
import os
import re
import sys
import time

import pandas as pd
import requests
import yfinance as yf

CONFIG = {
    "min_market_cap": 5e9,         # $5B
    "min_avg_volume": 2_000_000,   # shares/day
    "volume_days": 63,             # ~3 months of trading days
    "min_below_ath": 0.10,         # at least 10% below all-time high
    "rsi_period": 14,
    "rsi_ma_period": 14,
    "eps_quarters": 10,
    "min_eps_beats": 5,
    "av_max_calls": 20,            # Alpha Vantage free tier: 25/day, keep a margin
    "batch_size": 100,             # tickers per bulk price download
    "pause": 0.4,                  # seconds between per-ticker requests
}

NASDAQ_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt"
OTHER_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt"
# ADRs ("American Depositary Shares", e.g. TSM) are kept: any company listed on NYSE/Nasdaq counts.
BAD_NAME = re.compile(r"\b(warrants?|rights?|units?|preferred|notes|debentures)\b", re.I)

CRITERIA = ["pass_listing", "pass_equity", "pass_cap", "pass_volume", "pass_ath", "pass_rsi", "pass_eps"]

sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")


def log(msg):
    print(f"[{dt.datetime.now():%H:%M:%S}] {msg}", file=sys.stderr, flush=True)


# ---------- 1. Universe: NYSE + Nasdaq common stocks ----------

def _fetch_symbol_file(url):
    r = requests.get(url, timeout=30, headers={"User-Agent": "Mozilla/5.0"})
    r.raise_for_status()
    lines = [ln for ln in r.text.splitlines() if not ln.startswith("File Creation Time")]
    return pd.read_csv(io.StringIO("\n".join(lines)), sep="|", dtype=str, keep_default_na=False)


def get_universe():
    """Returns {yahoo_symbol: (name, exchange)} for NYSE and Nasdaq common stocks."""
    nasdaq = _fetch_symbol_file(NASDAQ_URL)
    nasdaq = nasdaq[(nasdaq["ETF"] == "N") & (nasdaq["Test Issue"] == "N")]
    other = _fetch_symbol_file(OTHER_URL)
    other = other[(other["Exchange"] == "N") & (other["ETF"] == "N") & (other["Test Issue"] == "N")]

    universe = {}
    for sym, name, exch in list(zip(nasdaq["Symbol"], nasdaq["Security Name"], ["NASDAQ"] * len(nasdaq))) + \
            list(zip(other["ACT Symbol"], other["Security Name"], ["NYSE"] * len(other))):
        if not sym or "$" in sym or BAD_NAME.search(name):
            continue
        universe[sym.replace(".", "-")] = (name, exch)  # Yahoo writes BRK.B as BRK-B
    return universe


# ---------- 2. Prices (bulk download) ----------

def download_prices(tickers, period):
    """Returns {ticker: DataFrame[Close, Volume]}; Close is split-adjusted, not dividend-adjusted.
    Tickers missing after the first pass get one slower retry pass."""
    out = _download_pass(tickers, period)
    missing = [t for t in tickers if t not in out]
    if missing:
        log(f"  {len(missing)} tickers had no prices; retrying them in 30s")
        time.sleep(30)
        out.update(_download_pass(missing, period))
    return out


def _download_pass(tickers, period):
    out = {}
    bs = CONFIG["batch_size"]
    for i in range(0, len(tickers), bs):
        batch = tickers[i:i + bs]
        data = None
        for attempt in range(3):
            try:
                data = yf.download(batch, period=period, interval="1d", auto_adjust=False,
                                   group_by="ticker", threads=True, progress=False)
                break
            except Exception as e:  # network / rate limit
                log(f"  download failed ({e}); retrying")
                time.sleep(10 * (attempt + 1))
        if data is None or data.empty:
            continue
        for t in batch:
            try:
                df = data[t] if isinstance(data.columns, pd.MultiIndex) else data
            except KeyError:
                continue
            df = df[["Close", "Volume"]].dropna(subset=["Close"])
            if len(df):
                out[t] = df
        log(f"  prices {period}: {min(i + bs, len(tickers))}/{len(tickers)}")
        time.sleep(CONFIG["pause"])
    return out


def wilder_rsi(close, n):
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    return 100 - 100 / (1 + gain / loss)


# ---------- 3. Company info ----------

RETRY_WAITS = [5, 20, 60]  # seconds; Yahoo's temporary 401 "Invalid Crumb" blocks clear within a minute


def get_info(t):
    """Company info with a market cap, or {} if Yahoo would not give one.
    yfinance often logs a 401 and returns an incomplete dict instead of raising, so check the content."""
    for wait in RETRY_WAITS + [None]:
        try:
            info = yf.Ticker(t).info or {}
            if _num(info.get("marketCap")):
                return info
        except Exception as e:
            log(f"  info {t} failed ({e})")
        if wait:
            log(f"  info {t}: no market cap, retrying in {wait}s")
            time.sleep(wait)
    try:  # last resort: price x shares from a different Yahoo endpoint
        mc = _num(yf.Ticker(t).fast_info.market_cap)
        if mc:
            log(f"  info {t}: using fast_info market cap")
            return {"marketCap": mc, "quoteType": "EQUITY"}
    except Exception as e:
        log(f"  fast_info {t} failed ({e})")
    return {}


# ---------- 4. Earnings (yfinance, Alpha Vantage backup) ----------

_av_calls = 0


def yf_earnings(t):
    """Most recent reported quarters as [(date, estimate, actual)], newest first."""
    ed = None
    for wait in RETRY_WAITS + [None]:
        try:
            ed = yf.Ticker(t).get_earnings_dates(limit=25)
        except Exception as e:
            log(f"  earnings {t} (yfinance) failed: {e}")
        if ed is not None and not ed.empty:
            break
        if wait:
            log(f"  earnings {t}: empty reply, retrying in {wait}s")
            time.sleep(wait)
    if ed is None or ed.empty:
        return []
    ed = ed.dropna(subset=["EPS Estimate", "Reported EPS"])
    ed = ed[~ed.index.duplicated()].sort_index(ascending=False)
    return [(d.date().isoformat(), float(r["EPS Estimate"]), float(r["Reported EPS"])) for d, r in ed.iterrows()]


def av_earnings(t):
    global _av_calls
    key = os.environ.get("ALPHAVANTAGE_API_KEY")
    if not key or _av_calls >= CONFIG["av_max_calls"]:
        return []
    _av_calls += 1
    try:
        r = requests.get("https://www.alphavantage.co/query",
                         params={"function": "EARNINGS", "symbol": t, "apikey": key}, timeout=30)
        quarters = r.json().get("quarterlyEarnings") or []  # rate-limit replies carry no such key
    except Exception as e:
        log(f"  earnings {t} (Alpha Vantage) failed: {e}")
        return []
    rows = []
    for q in quarters:
        try:
            rows.append((q["reportedDate"], float(q["estimatedEPS"]), float(q["reportedEPS"])))
        except (KeyError, TypeError, ValueError):  # "None" values for missing estimates
            continue
    return sorted(rows, reverse=True)


def eps_record(t):
    n = CONFIG["eps_quarters"]
    rows, source = yf_earnings(t), "yfinance"
    if len(rows) < n:
        backup = av_earnings(t)
        if len(backup) > len(rows):
            rows, source = backup, "alphavantage"
    rows = rows[:n]
    return {
        "eps_quarters": len(rows),
        "eps_beats": sum(1 for _, est, act in rows if act > est),
        "eps_source": source,
    }


# ---------- Screening pipeline ----------

def _num(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(v) or math.isinf(v) else v


def screen(tickers, universe, prune=True):
    """prune=True drops a ticker at its first failed criterion (full scan).
    prune=False evaluates every criterion for every ticker (test mode)."""
    c = CONFIG
    rows = {t: {"ticker": t, "name": universe.get(t, ("", ""))[0], "exchange": universe.get(t, ("", ""))[1],
                "pass_listing": t in universe} for t in tickers}
    funnel = {"universe": len(tickers)}

    def survivors(*keys):
        return [t for t in rows if not prune or all(rows[t].get(k) for k in keys)]

    # Stage A: volume + RSI from one year of daily prices
    log(f"Stage A: volume & RSI for {len(tickers)} tickers")
    px = download_prices(tickers, "1y")
    for t in tickers:
        r, df = rows[t], px.get(t)
        if df is None or len(df) < c["volume_days"]:
            r["error"] = "no price data"
            continue
        rsi = wilder_rsi(df["Close"], c["rsi_period"])
        rsi_ma = rsi.rolling(c["rsi_ma_period"]).mean()
        r["price"] = _num(df["Close"].iloc[-1])
        r["price_date"] = df.index[-1].date().isoformat()
        r["avg_volume"] = _num(df["Volume"].tail(c["volume_days"]).mean())
        r["rsi"], r["rsi_ma"] = _num(rsi.iloc[-1]), _num(rsi_ma.iloc[-1])
        r["pass_volume"] = (r["avg_volume"] or 0) > c["min_avg_volume"]
        r["pass_rsi"] = r["rsi"] is not None and r["rsi_ma"] is not None and r["rsi"] < r["rsi_ma"]
    alive = survivors("pass_listing", "pass_volume", "pass_rsi")
    funnel["volume_and_rsi"] = len(alive)

    # Stage B: market cap (country is informational only; foreign listings/ADRs count)
    log(f"Stage B: company info for {len(alive)} tickers")
    for i, t in enumerate(alive, 1):
        info, r = get_info(t), rows[t]
        if not info:
            r["error"] = "market cap unavailable from Yahoo"
        r["name"] = info.get("shortName") or r["name"]
        r["sector"] = info.get("sector")
        r["country"] = info.get("country")
        r["market_cap"] = _num(info.get("marketCap"))
        r["pass_equity"] = info.get("quoteType") == "EQUITY"
        r["pass_cap"] = (r["market_cap"] or 0) > c["min_market_cap"]
        if i % 50 == 0:
            log(f"  info {i}/{len(alive)}")
        time.sleep(c["pause"])
    alive = survivors("pass_equity", "pass_cap")
    funnel["cap"] = len(alive)

    # Stage C: all-time high from full history
    log(f"Stage C: all-time high for {len(alive)} tickers")
    hist = download_prices(alive, "max")
    for t in alive:
        r, df = rows[t], hist.get(t)
        if df is None or r.get("price") is None:
            continue
        r["ath"] = _num(df["Close"].max())
        r["pct_below_ath"] = 1 - r["price"] / r["ath"] if r["ath"] else None
        r["pass_ath"] = r["pct_below_ath"] is not None and r["pct_below_ath"] >= c["min_below_ath"]
    alive = survivors("pass_ath")
    funnel["below_ath"] = len(alive)

    # Stage D: EPS beats
    log(f"Stage D: earnings for {len(alive)} tickers")
    for t in alive:
        r = rows[t]
        r.update(eps_record(t))
        r["pass_eps"] = r["eps_quarters"] >= c["eps_quarters"] and r["eps_beats"] >= c["min_eps_beats"]
        if r["eps_quarters"] < c["eps_quarters"]:
            r["error"] = f"only {r['eps_quarters']} quarters of EPS data"
        time.sleep(c["pause"])

    for r in rows.values():
        for k in CRITERIA:
            r.setdefault(k, False)
        r["pass_all"] = all(r[k] for k in CRITERIA)
    funnel["passed"] = sum(r["pass_all"] for r in rows.values())
    # Stocks that passed Stage A but could not be fully checked because data was missing
    funnel["data_errors"] = sum(1 for r in rows.values()
                                if r.get("error") and r.get("pass_volume") and r.get("pass_rsi"))
    log(f"Funnel: {funnel}")
    return list(rows.values()), funnel


def write_results(rows, funnel, path):
    passed = sorted((r for r in rows if r["pass_all"]), key=lambda r: -(r.get("market_cap") or 0))
    payload = {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="minutes"),
        "criteria": CONFIG,
        "funnel": funnel,
        "alphavantage_calls": _av_calls,
        "results": passed,
        "data_errors": [{"ticker": r["ticker"], "error": r["error"]} for r in rows
                        if r.get("error") and r.get("pass_volume") and r.get("pass_rsi")],
    }
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=1, ensure_ascii=False)
    log(f"Wrote {len(passed)} stocks to {path}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tickers", nargs="+", help="evaluate only these tickers, every criterion")
    ap.add_argument("--out", default="docs/results.json")
    args = ap.parse_args()

    log("Loading NYSE + Nasdaq symbol lists")
    universe = get_universe()
    log(f"  {len(universe)} common stocks")
    if args.tickers:
        rows, funnel = screen([t.upper() for t in args.tickers], universe, prune=False)
        print(pd.DataFrame(rows).to_string())
    else:
        rows, funnel = screen(sorted(universe), universe, prune=True)
        # If Yahoo blocked a big share of requests, keep yesterday's page and fail the run
        # (GitHub emails on failure) rather than publish a misleading list.
        if funnel["data_errors"] > 0.2 * max(funnel["volume_and_rsi"], 1):
            log(f"ERROR: {funnel['data_errors']} stocks lacked data; not publishing results")
            sys.exit(1)
        write_results(rows, funnel, args.out)


if __name__ == "__main__":
    main()
