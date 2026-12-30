# SmartAPI backtesting setup

Downloads historical candles from Angel One SmartAPI. It contains no order code.

## Setup

    python3.11 -m venv .venv
    .venv/bin/pip install -r requirements.txt
    cp -n .env.example .env   # then replace the made-up values

## Fetch candles

    .venv/bin/python fetch_candles.py SBIN-EQ ONE_DAY 2026-01-01 2026-12-29
    .venv/bin/python fetch_candles.py SBIN-EQ FIVE_MINUTE 2026-12-01 2026-12-29

CSV files and gap reports are written to `data/`.

## Callback page

`callback-page/` is a static page. The Vercel project `smartapi-callback` deploys it
from this repository, with **Root Directory** set to `callback-page`.
