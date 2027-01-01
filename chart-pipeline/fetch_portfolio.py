#!/usr/bin/env python3
"""
Portfolio Data Fetcher  (yfinance edition)
==========================================
Fetches OHLCV data from Yahoo Finance for all tickers × all intervals
configured in portfolio_config.json. Saves one CSV per ticker/interval pair.

No API key required.

Usage:
    python3 fetch_portfolio.py                     # fetch all tickers & intervals, rebuild dashboard
    python3 fetch_portfolio.py --interval 1day     # fetch only the 1day interval
    python3 fetch_portfolio.py --ticker SWDA SGLN  # fetch only specific tickers
    python3 fetch_portfolio.py --no-dash           # fetch only, skip dashboard generation
    python3 fetch_portfolio.py --dash              # rebuild dashboard from existing CSVs, no fetch
"""

import argparse
import json
import sys
from pathlib import Path

try:
    import yfinance as yf
except ImportError:
    print("ERROR: yfinance not installed. Run: pip install yfinance --break-system-packages")
    sys.exit(1)

try:
    import pandas as pd
except ImportError:
    print("ERROR: pandas not installed. Run: pip install pandas --break-system-packages")
    sys.exit(1)

SCRIPT_DIR  = Path(__file__).parent
CONFIG_FILE = SCRIPT_DIR / "portfolio_config.json"

# Maps config interval id -> (yfinance interval string, yfinance period string)
INTERVAL_MAP = {
    "1h":    ("1h",  "60d"),   # ~60 days of hourly bars
    "1day":  ("1d",  "2y"),    # 2 years of daily bars
    "1week": ("1wk", "10y"),   # 10 years of weekly bars
}


def load_config():
    if not CONFIG_FILE.exists():
        print(f"ERROR: Config file not found: {CONFIG_FILE}")
        sys.exit(1)
    with open(CONFIG_FILE) as f:
        return json.load(f)


def fix_scale_discontinuity(df, symbol, interval_id):
    """
    Detect and fix 100× scale inconsistencies in Yahoo Finance data.

    Yahoo Finance occasionally returns some bars for an LSE ticker in GBP
    (pounds) while the rest are in GBp (pence).  After the /100 normalisation
    the affected rows end up ~100× too small (or too large).

    Strategy: compare every bar to the GLOBAL median of the whole series.
    Because typically <20% of bars are corrupted, the global median is
    dominated by the correct values and gives a reliable reference even when
    the bad data spans a consecutive multi-week block (where a rolling window
    would itself get corrupted).

    Any bar whose close is more than 10× away from the global median is
    assumed to be a unit error and is multiplied or divided by 100.
    """
    if len(df) < 5:
        return df

    ref = df["Close"].median()      # robust even with <50 % corrupt bars
    if ref == 0:
        return df

    too_low  = df["Close"] < (ref / 10)   # > 10× below global median
    too_high = df["Close"] > (ref * 10)   # > 10× above global median

    if too_low.any():
        n = int(too_low.sum())
        print(f"\n    ⚠  {symbol}/{interval_id}: {n} bar(s) are >10× below series median "
              f"— multiplying OHLC by 100 to fix unit mismatch")
        for col in ["Open", "High", "Low", "Close"]:
            df.loc[too_low, col] = df.loc[too_low, col] * 100.0

    if too_high.any():
        n = int(too_high.sum())
        print(f"\n    ⚠  {symbol}/{interval_id}: {n} bar(s) are >10× above series median "
              f"— dividing OHLC by 100 to fix unit mismatch")
        for col in ["Open", "High", "Low", "Close"]:
            df.loc[too_high, col] = df.loc[too_high, col] / 100.0

    return df


def drop_blank_bars(df, symbol, interval_id):
    """
    Remove every bar that has no open, high, low or close price.

    Yahoo Finance sometimes returns a volume but no prices for the newest LSE
    daily bar until later in the day (seen 2026-12-24 to 2027-01-01). A blank
    bar must never reach a CSV or the dashboard.

    When the newest DAILY bar is blank it also prints a line that starts with
    "HOLD:". The live page can already hold that day's prices, so the morning
    routine does not push on a HOLD line.
    """
    blank = df[["Open", "High", "Low", "Close"]].isna().any(axis=1)
    if not blank.any():
        return df

    days = ", ".join(str(d)[:16] for d in df.index[blank][-3:])
    print(f"\n    WARNING  {symbol}/{interval_id}: dropped {int(blank.sum())} bar(s) "
          f"with no price (latest: {days})")
    if interval_id == "1day" and bool(blank.iloc[-1]):
        print(f"    HOLD: {symbol} newest daily bar {str(df.index[-1])[:10]} has no price")
    return df[~blank].copy()


def fold_extra_week(df, symbol, interval_id):
    """
    Yahoo Finance sometimes adds the latest trading day as an extra bar after
    the current weekly bar. That week then counts twice in every average
    (seen 2027-01-01: NVDA 20-week average 182.28, correct 186.25).

    When the last weekly bar starts less than 6 days after the bar before it,
    fold it into that bar.
    """
    if interval_id != "1week" or len(df) < 2:
        return df
    if (df.index[-1] - df.index[-2]).days >= 6:
        return df

    last, prev = df.iloc[-1], df.index[-2]
    df = df.iloc[:-1].copy()
    df.loc[prev, "High"]  = max(df.loc[prev, "High"], last["High"])
    df.loc[prev, "Low"]   = min(df.loc[prev, "Low"],  last["Low"])
    df.loc[prev, "Close"] = last["Close"]
    print(f"\n    NOTE  {symbol}/{interval_id}: folded an extra bar into the week of {str(prev)[:10]}")
    return df


def fetch_ohlcv(symbol, yf_symbol, interval_id):
    """
    Fetch OHLCV data from Yahoo Finance via yfinance.
    Returns (DataFrame, None) on success or (None, error_string) on failure.
    Prices are normalised to GBP (not GBp pence) for LSE tickers.
    """
    if interval_id not in INTERVAL_MAP:
        return None, f"Unknown interval: {interval_id}"

    yf_interval, yf_period = INTERVAL_MAP[interval_id]

    try:
        ticker = yf.Ticker(yf_symbol)
        df = ticker.history(period=yf_period, interval=yf_interval, auto_adjust=True)

        if df is None or df.empty:
            return None, "No data returned"

        df = drop_blank_bars(df, symbol, interval_id)
        if df.empty:
            return None, "Every bar returned has no price"
        df = fold_extra_week(df, symbol, interval_id)

        # Detect currency and convert pence -> pounds where needed.
        # Yahoo Finance returns some LSE ETFs in GBp (pence); normalise to GBP.
        currency = ""
        try:
            currency = ticker.fast_info.currency
        except Exception:
            try:
                currency = ticker.info.get("currency", "")
            except Exception:
                pass

        if currency == "GBp":
            for col in ["Open", "High", "Low", "Close"]:
                if col in df.columns:
                    df[col] = df[col] / 100.0

        # Fix any 100× scale discontinuities (Yahoo Finance data quality issue
        # where some bars are returned in different units than the rest).
        # Only LSE tickers (.L) can have the GBP/GBp mix. A non-LSE series
        # (NVDA) can rise over 10x for real, so the median test would
        # corrupt it (2026-12-14: 67 NVDA weekly bars wrongly divided by 100).
        if yf_symbol.upper().endswith(".L"):
            df = fix_scale_discontinuity(df, symbol, interval_id)

        # Standardise columns to lowercase
        df = df.reset_index()
        df.columns = [c.lower() for c in df.columns]

        # yfinance uses 'datetime' for intraday, 'date' for daily/weekly
        if "datetime" in df.columns:
            df = df.rename(columns={"datetime": "date"})

        # Keep only OHLCV columns
        cols = ["date", "open", "high", "low", "close"]
        if "volume" in df.columns:
            cols.append("volume")
        df = df[cols].copy()

        # Strip timezone info so CSV stays clean
        df["date"] = pd.to_datetime(df["date"]).dt.tz_localize(None)
        df = df.sort_values("date").reset_index(drop=True)

        return df, None

    except Exception as e:
        return None, f"Error: {e}"


def csv_path(output_dir, symbol, interval):
    return Path(output_dir) / f"{symbol.upper()}_{interval}.csv"


def save_csv(df, output_dir, symbol, interval):
    Path(output_dir).mkdir(parents=True, exist_ok=True)
    path = csv_path(output_dir, symbol, interval)
    df.to_csv(path, index=False)
    return path


def main():
    parser = argparse.ArgumentParser(description="Portfolio Data Fetcher (yfinance)")
    parser.add_argument("--interval", nargs="+", metavar="IV",
                        help="Fetch only these interval(s), e.g. --interval 1day 1week")
    parser.add_argument("--ticker", nargs="+", metavar="SYM",
                        help="Fetch only these tickers by display symbol, e.g. --ticker SWDA SGLN")
    parser.add_argument("--no-dash", action="store_true",
                        help="Fetch data only, skip dashboard generation")
    parser.add_argument("--dash", action="store_true",
                        help="Rebuild dashboard from existing CSVs without fetching")
    args = parser.parse_args()

    config     = load_config()
    tickers    = config.get("tickers", [])
    intervals  = config.get("intervals", [{"id": "1day", "label": "1D"}])
    output_dir = SCRIPT_DIR / config.get("output_dir", "portfolio_data")

    # Apply filters
    if args.ticker:
        syms    = [s.upper() for s in args.ticker]
        tickers = [t for t in tickers if t["symbol"].upper() in syms]
    if args.interval:
        ivs       = args.interval
        intervals = [iv for iv in intervals if iv["id"] in ivs]

    # -- Fetch mode ------------------------------------------------------------
    if not args.dash:
        total = len(tickers) * len(intervals)
        print(f"\nFetching {len(tickers)} tickers x {len(intervals)} intervals "
              f"= {total} requests  (Yahoo Finance / yfinance)\n")
        print(f"{'Ticker':<8}  {'YF Symbol':<10}  {'Interval':<8}  Result")
        print("-" * 60)

        succeeded, failed = [], []

        for ticker in tickers:
            symbol    = ticker["symbol"]
            yf_symbol = ticker.get("yf_symbol", symbol)

            for iv in intervals:
                iv_id = iv["id"]
                print(f"  {symbol:<8}  {yf_symbol:<10}  {iv_id:<8} ", end="", flush=True)

                df, err = fetch_ohlcv(symbol, yf_symbol, iv_id)

                if df is not None:
                    save_csv(df, output_dir, symbol, iv_id)
                    print(f"OK  {len(df)} bars")
                    succeeded.append(f"{symbol}/{iv_id}")
                else:
                    print(f"FAIL  {err}")
                    failed.append((symbol, iv_id, err))

        print(f"\n{'-' * 60}")
        print(f"  Done: {len(succeeded)}/{total} succeeded")
        if failed:
            print(f"\n  Failed fetches:")
            for sym, iv, reason in failed:
                print(f"    {sym:<8} {iv:<8} {reason}")
        print()

    # -- Dashboard -------------------------------------------------------------
    if not args.no_dash:
        import subprocess
        gen = SCRIPT_DIR / "generate_dashboard.py"
        if gen.exists():
            print("Building dashboard...")
            subprocess.run([sys.executable, str(gen)], check=False)
        else:
            print("NOTE: generate_dashboard.py not found -- skipping dashboard.")


if __name__ == "__main__":
    main()
