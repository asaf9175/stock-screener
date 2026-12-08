# Stock Screener — project notes for Claude

## Working with the user
- Explain everything in simple Hebrew, step by step. The user is not a programmer.
- Show a plan before writing significant new code.
- Free tools only: yfinance (primary), Alpha Vantage free tier (backup, 25 requests/day), GitHub Actions, GitHub Pages. Never suggest paid services.
- This is a screening tool, not investment advice. Never give personalized investment advice.

## Screening criteria (all must pass)
1. Listed on NYSE or Nasdaq (Nasdaq Trader symbol files; NYSE = Exchange "N" in otherlisted.txt), any country — foreign companies and ADRs (e.g. TSM) are included (user decision, 2026-12-08). No ETFs, test issues, warrants, units, rights, preferreds.
2. Market cap > $5B (`info.marketCap`) (lowered from $10B, 2026-12-08).
3. Average daily volume over the last 63 trading days (~3 months) > 2,000,000 shares.
4. Last close at least 10% BELOW the all-time high close, i.e. close <= 90% of ATH, no upper limit on the drop (user decision, 2026-12-08). ATH = split-adjusted, not dividend-adjusted close (`auto_adjust=False`, column `Close`).
5. RSI(14, Wilder smoothing) on daily closes is below its own 14-day simple moving average (last day).
6. At least 5 of the last 10 reported quarters with Reported EPS > EPS Estimate (strictly greater). Source: `Ticker.get_earnings_dates`; Alpha Vantage `EARNINGS` only if yfinance has fewer than 10 quarters. Fewer than 10 quarters available anywhere → mark "insufficient data", not pass.

All thresholds live in the `CONFIG` dict at the top of `screener.py`.

## Layout
- `screener.py` — the screener. `python screener.py` = full market; `python screener.py --tickers AAPL MSFT ...` = evaluate every criterion for the given tickers (no early exit).
- `test_20.py` — runs the 20-stock sanity test and prints a pass/fail table.
- `docs/` — GitHub Pages site (`index.html` reads `results.json`).
- `.github/workflows/daily.yml` — daily run (planned).

## Environment
- Windows, Python 3.15 in `.venv` (`.\.venv\Scripts\python.exe`). Alpha Vantage key comes from env var `ALPHAVANTAGE_API_KEY` (GitHub Secret in Actions) — never commit it.
