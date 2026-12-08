"""Sanity test: run every criterion on 20 well-known tickers and print a pass/fail table."""
import os

import pandas as pd

import screener

TICKERS = [
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "AVGO", "JPM", "V", "WMT",
    "COST", "LLY", "XOM", "KO", "NFLX",
    "BRK-B",  # symbol with a dot on the exchange (BRK.B)
    "INTC", "PFE",  # usually far from their all-time highs
    "TSM",  # NYSE-listed Taiwanese ADR -> must be included
    "AAL",  # ~$8B company -> passes the $5B market-cap filter
]


def mark(v):
    return "V" if v else "x"


def main():
    universe = screener.get_universe()
    rows, _ = screener.screen(TICKERS, universe, prune=False)
    df = pd.DataFrame(rows)

    table = pd.DataFrame({
        "ticker": df["ticker"],
        "exch": df["exchange"],
        "country": df["country"].fillna("?").str.slice(0, 13),
        "cap $B": (df["market_cap"] / 1e9).round(0),
        "vol M": (df["avg_volume"] / 1e6).round(1),
        "%<ATH": (df["pct_below_ath"] * 100).round(1),
        "RSI": df["rsi"].round(1),
        "RSI MA": df["rsi_ma"].round(1),
        "EPS beats": df["eps_beats"].astype("Int64").astype(str) + "/" + df["eps_quarters"].astype("Int64").astype(str),
        "list": df["pass_listing"].map(mark),
        "equity": df["pass_equity"].map(mark),
        "cap": df["pass_cap"].map(mark),
        "vol": df["pass_volume"].map(mark),
        "ATH": df["pass_ath"].map(mark),
        "RSI<MA": df["pass_rsi"].map(mark),
        "EPS": df["pass_eps"].map(mark),
        "ALL": df["pass_all"].map(lambda v: "PASS" if v else ""),
    })
    pd.set_option("display.width", 250)
    print(table.to_string(index=False))
    print(f"\nprice date: {df['price_date'].dropna().max()}   passed all: {int(df['pass_all'].sum())}/{len(df)}")

    os.makedirs("output", exist_ok=True)
    df.to_csv("output/test_20.csv", index=False, encoding="utf-8-sig")
    print("full details: output/test_20.csv")


if __name__ == "__main__":
    main()
