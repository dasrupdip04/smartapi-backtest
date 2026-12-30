#!/usr/bin/env python3
"""Download historical candles from Angel One SmartAPI to CSV and report gaps.

Read-only: it logs in, looks up a symbol token and reads candles.

Example:
    python fetch_candles.py SBIN-EQ ONE_DAY 2026-01-01 2026-12-29
"""
import argparse
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import pyotp
import requests
from dotenv import dotenv_values
from logzero import logger as sdk_logger

# On a failed request the SDK logs headers and body, which include the API key,
# PIN and TOTP. Disable its logger before anything can write to it.
sdk_logger.disabled = True

from SmartApi import SmartConnect  # noqa: E402

ROOT = Path(__file__).resolve().parent
IST = timezone(timedelta(hours=5, minutes=30))
ENV_KEYS = ("ANGEL_API_KEY", "ANGEL_CLIENT_CODE", "ANGEL_PIN", "ANGEL_TOTP_SECRET")

# interval: (minutes per candle, days per request)
# Published maxima are 30/60/100/100/200/200/400/2000 days. ONE_MINUTE uses 20
# so that one response stays well below any row cap.
INTERVALS = {
    "ONE_MINUTE": (1, 20),
    "THREE_MINUTE": (3, 60),
    "FIVE_MINUTE": (5, 100),
    "TEN_MINUTE": (10, 100),
    "FIFTEEN_MINUTE": (15, 200),
    "THIRTY_MINUTE": (30, 200),
    "ONE_HOUR": (60, 400),
    "ONE_DAY": (None, 2000),
}

SCRIP_MASTER_URL = (
    "https://margincalculator.angelone.in/OpenAPI_File/files/OpenAPIScripMaster.json"
)

# Session hours used for the intraday gap check.
SESSION_EXCHANGES = {"NSE", "BSE", "NFO", "BFO"}
SESSION_OPEN, SESSION_CLOSE = (9, 15), (15, 30)

# Seconds between requests. The published per-minute limits disagree
# (80 to 180), so this stays below the lowest one.
MIN_GAP_SECONDS = 1.0
MAX_ATTEMPTS = 5
_last_call = 0.0


def call(fn, *args):
    """Call an SDK method, throttled, retrying rate limits and network errors."""
    global _last_call
    for attempt in range(1, MAX_ATTEMPTS + 1):
        time.sleep(max(0.0, _last_call + MIN_GAP_SECONDS - time.monotonic()))
        _last_call = time.monotonic()
        try:
            response = fn(*args)
            if response.get("status"):
                return response
            error = f"{response.get('errorcode', '')} {response.get('message', '')}".strip()
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
        retryable = any(
            s in error.lower()
            for s in ("access rate", "too many", "timeout", "timed out", "connection", "ab1004")
        )
        if not retryable or attempt == MAX_ATTEMPTS:
            raise RuntimeError(error[:300])
        wait = 5 * 2 ** (attempt - 1)
        print(f"  retrying in {wait}s ({error[:80]})")
        time.sleep(wait)


def login():
    env = dotenv_values(ROOT / ".env")
    missing = [k for k in ENV_KEYS if not env.get(k)]
    if missing:
        sys.exit(f"Fill in these names in .env: {', '.join(missing)}")
    try:
        totp = pyotp.TOTP(env["ANGEL_TOTP_SECRET"].replace(" ", "")).now()
    except Exception:
        sys.exit("ANGEL_TOTP_SECRET is not a valid base32 secret.")

    api = SmartConnect(api_key=env["ANGEL_API_KEY"])
    # Not retried: repeated bad logins can lock the account.
    try:
        session = api.generateSession(env["ANGEL_CLIENT_CODE"], env["ANGEL_PIN"], totp)
    except Exception as exc:
        sys.exit(f"Login failed ({type(exc).__name__}). Check .env and your connection.")
    if not session.get("status"):
        sys.exit(f"Login failed: {session.get('errorcode')} {session.get('message')}")
    return api


def find_token(exchange, symbol):
    """Look up the token in Angel One's public instrument list.

    Used instead of searchScrip, which is refused for dormant demat accounts.
    """
    try:
        response = requests.get(SCRIP_MASTER_URL, timeout=120)
        response.raise_for_status()
        instruments = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise RuntimeError(f"could not load the instrument list ({type(exc).__name__}); use --token")
    for item in instruments:
        if item["exch_seg"] == exchange and item["symbol"].upper() == symbol.upper():
            return item["token"]
    sys.exit(f"No exact match for {symbol} on {exchange}.")


def chunks(start, end, days):
    """Split the inclusive date range into spans of at most `days` days."""
    while start <= end:
        stop = min(start + timedelta(days=days - 1), end)
        yield start, stop
        start = stop + timedelta(days=1)


def download(api, exchange, token, interval, start, end):
    rows = []
    for a, b in chunks(start, end, INTERVALS[interval][1]):
        params = {
            "exchange": exchange,
            "symboltoken": token,
            "interval": interval,
            "fromdate": f"{a} 00:00",
            "todate": f"{b} 23:59",
        }
        data = call(api.getCandleData, params).get("data") or []
        print(f"  {interval} {a} to {b}: {len(data)} candles")
        rows.extend(data)
    df = pd.DataFrame(rows, columns=["timestamp", "open", "high", "low", "close", "volume"])
    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True).dt.tz_convert(IST)
    return df.drop_duplicates("timestamp").sort_values("timestamp").reset_index(drop=True)


def find_gaps(df, exchange, interval, start, end, daily_dates, now):
    """Return one row per missing day or missing run of candles.

    daily_dates: dates that have a daily candle, used to tell a real intraday
    gap from a holiday. None when checking daily data itself.
    """
    minutes = INTERVALS[interval][0]
    have = set(df["timestamp"])
    have_dates = {t.date() for t in have}
    gaps = []
    day = start
    while day <= min(end, now.date()):
        traded = daily_dates is not None and day in daily_dates
        if day not in have_dates:
            session_started = day < now.date() or (now.hour, now.minute) >= SESSION_CLOSE
            if traded:
                gaps.append((day, "day missing", "", "", "a daily candle exists"))
            elif day.weekday() < 5 and session_started:
                gaps.append((day, "no data", "", "", "weekday: holiday or gap"))
        elif minutes and exchange in SESSION_EXCHANGES:
            opening = datetime(day.year, day.month, day.day, *SESSION_OPEN, tzinfo=IST)
            closing = opening.replace(hour=SESSION_CLOSE[0], minute=SESSION_CLOSE[1])
            step = timedelta(minutes=minutes)
            slot, run = opening, []
            while slot < closing:
                if slot not in have and slot + step <= now:
                    run.append(slot)
                elif run:
                    gaps.append(_run(day, run))
                    run = []
                slot += step
            if run:
                gaps.append(_run(day, run))
        day += timedelta(days=1)
    return pd.DataFrame(gaps, columns=["date", "type", "from", "to", "detail"])


def _run(day, run):
    return (day, "candles missing", f"{run[0]:%H:%M}", f"{run[-1]:%H:%M}", f"{len(run)} candles")


def main():
    parser = argparse.ArgumentParser(description="Download Angel One candles to data/.")
    parser.add_argument("symbol", help="trading symbol, e.g. SBIN-EQ")
    parser.add_argument("interval", type=str.upper, choices=INTERVALS)
    parser.add_argument("start", type=date.fromisoformat, help="YYYY-MM-DD")
    parser.add_argument("end", type=date.fromisoformat, help="YYYY-MM-DD, inclusive")
    parser.add_argument("--exchange", default="NSE", type=str.upper)
    parser.add_argument("--token", help="symbol token; skips the lookup")
    args = parser.parse_args()
    if args.start > args.end:
        parser.error("start is after end")

    os.chdir(ROOT)  # the SDK creates logs/ in the working directory
    api = login()
    try:
        token = args.token or find_token(args.exchange, args.symbol)
        df = download(api, args.exchange, token, args.interval, args.start, args.end)
        daily_dates = None
        if args.interval != "ONE_DAY":
            daily = download(api, args.exchange, token, "ONE_DAY", args.start, args.end)
            daily_dates = {t.date() for t in daily["timestamp"]}
    except RuntimeError as exc:
        sys.exit(f"Download failed: {exc}")
    if df.empty:
        sys.exit("No candles returned; nothing saved.")

    out = ROOT / "data"
    out.mkdir(exist_ok=True)
    safe = args.symbol.replace("/", "_").replace(" ", "_")
    stem = f"{args.exchange}_{safe}_{args.interval}_{args.start}_{args.end}"
    df.to_csv(out / f"{stem}.csv", index=False)
    print(f"Saved {len(df)} candles to data/{stem}.csv")
    print(f"First: {df['timestamp'].iloc[0]}  Last: {df['timestamp'].iloc[-1]}")

    gaps = find_gaps(df, args.exchange, args.interval, args.start, args.end,
                     daily_dates, datetime.now(IST))
    if args.interval != "ONE_DAY" and args.exchange not in SESSION_EXCHANGES:
        print(f"Note: missing candles within a day are not checked for {args.exchange}.")
    if gaps.empty:
        print("No gaps found.")
        return
    gaps.to_csv(out / f"{stem}_gaps.csv", index=False)
    print(f"\n{len(gaps)} gaps (full list in data/{stem}_gaps.csv):")
    print(gaps.head(40).to_string(index=False))


if __name__ == "__main__":
    main()
