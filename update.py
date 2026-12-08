#!/usr/bin/env python3
"""
NSE Expiry Tracker - data updater
=================================
Downloads NSE bhavcopies and writes data/cycle.json, which the Google Sheet
(Apps Script) reads.

Every run it works out the current expiry cycle by itself:
  * expiry      = last Tuesday of the month
  * clearing    = the trading day BEFORE the previous expiry
                  (e.g. expiry Tue 24 Nov -> clearing Mon 23 Nov; holidays are
                  detected automatically, because NSE publishes no bhavcopy)
  * dates       = every trading day after clearing (so starting on the
                  previous expiry day), up to today / current expiry

Usage
  python update.py           -> update data/ only (used by GitHub Actions)
  python update.py --push    -> update data/ and git commit + push (use on your PC)
"""

import csv
import datetime as dt
import io
import json
import os
import subprocess
import sys
import time
import zipfile
from zoneinfo import ZoneInfo

import requests

# ----------------------------------------------------------------- settings
INCLUDE_ALL_FO_STOCKS = False  # False: only sectors.csv, in its order; True: + every F&O stock
SPLIT_THRESHOLD = 0.02   # NSE adjusts "previous close" on split/bonus ex-dates; bigger gaps = corporate action
INDEX_NAMES = {"NIFTY": "Nifty 50", "BANKNIFTY": "Nifty Bank"}  # sheet symbol -> NSE index name
IST = ZoneInfo("Asia/Kolkata")

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, "data")
CLOSES_DIR = os.path.join(DATA, "bhav")     # {SYMBOL: [close, NSE previous close]}
CYCLES_DIR = os.path.join(DATA, "cycles")
SECTORS_CSV = os.path.join(ROOT, "sectors.csv")

ONE_DAY = dt.timedelta(days=1)
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/",
}


class NseBlocked(Exception):
    """NSE did not answer (timeout / 403 / 5xx) - not the same as 'no file'."""


# --------------------------------------------------------------- download
_session = None


def _nse():
    global _session
    if _session is None:
        _session = requests.Session()
        _session.headers.update(HEADERS)
        try:  # picks up the cookies NSE sometimes wants
            _session.get("https://www.nseindia.com", timeout=15)
        except requests.RequestException:
            pass
    return _session


def fetch(url):
    """Return file bytes, or None if NSE has no such file (404)."""
    last = None
    for _ in range(2):
        try:
            r = _nse().get(url, timeout=(10, 45))
        except requests.RequestException as e:
            last = str(e)
            time.sleep(3)
            continue
        if r.status_code == 404:
            return None
        if r.status_code == 200:
            return r.content
        last = f"HTTP {r.status_code}"
        time.sleep(3)
    raise NseBlocked(f"{url} -> {last}")


def _csv_text(content):
    if content[:2] == b"PK":  # zip file
        with zipfile.ZipFile(io.BytesIO(content)) as z:
            return z.read(z.namelist()[0]).decode("utf-8", "replace")
    return content.decode("utf-8", "replace")


def _col(head, *names):
    for n in names:
        if n in head:
            return head.index(n)
    return None


def parse_cm(content):
    """Bhavcopy -> {SYMBOL: [close, previous close]}. EQ series preferred."""
    try:
        rows = list(csv.reader(io.StringIO(_csv_text(content))))
    except (zipfile.BadZipFile, csv.Error):
        return None
    if len(rows) < 2:
        return None
    head = [h.strip() for h in rows[0]]
    i_sym = _col(head, "TckrSymb", "SYMBOL")
    i_ser = _col(head, "SctySrs", "SERIES")
    i_cls = _col(head, "ClsPric", "CLOSE_PRICE")
    i_prv = _col(head, "PrvsClsgPric", "PREV_CLOSE")
    if i_sym is None or i_cls is None:
        return None  # an error page, not a bhavcopy
    eq, other = {}, {}
    for row in rows[1:]:
        try:
            sym = row[i_sym].strip().upper()
            px = [float(row[i_cls].strip()), None]
        except (IndexError, ValueError):
            continue
        try:
            px[1] = float(row[i_prv].strip()) if i_prv is not None else None
        except (IndexError, ValueError):
            pass
        ser = row[i_ser].strip().upper() if i_ser is not None else "EQ"
        if ser == "EQ":
            eq[sym] = px
        else:
            other.setdefault(sym, px)
    for s, px in other.items():
        eq.setdefault(s, px)
    return eq


def cm_urls(d):
    return [
        f"https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_{d:%Y%m%d}_F_0000.csv.zip",
        f"https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{d:%d%m%Y}.csv",
    ]


def closes_for(d):
    """{SYMBOL: [close, prev close]} for one day (cached in data/bhav), or None if no trading."""
    path = os.path.join(CLOSES_DIR, f"{d:%Y-%m-%d}.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    for url in cm_urls(d):
        content = fetch(url)
        if content is None:
            continue
        prices = parse_cm(content)
        if prices:
            os.makedirs(CLOSES_DIR, exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(prices, f, separators=(",", ":"), sort_keys=True)
            return prices
    return None


def index_closes_for(d):
    """Closing values of the indices in INDEX_NAMES for one day (cached in data/index_closes)."""
    path = os.path.join(DATA, "index_closes", f"{d:%Y-%m-%d}.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    content = fetch(f"https://nsearchives.nseindia.com/content/indices/ind_close_all_{d:%d%m%Y}.csv")
    if content is None:
        return {}
    rows = list(csv.reader(io.StringIO(_csv_text(content))))
    if not rows:
        return {}
    head = [h.strip() for h in rows[0]]
    i_name, i_cls = _col(head, "Index Name"), _col(head, "Closing Index Value")
    if i_name is None or i_cls is None:
        return {}
    by_name = {}
    for r in rows[1:]:
        try:
            by_name[r[i_name].strip().upper()] = float(r[i_cls].strip())
        except (IndexError, ValueError):
            continue
    out = {sym: by_name[name.upper()] for sym, name in INDEX_NAMES.items() if name.upper() in by_name}
    if out:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(out, f)
    return out


def prices_for(d):
    """Stocks + indices for one day, or None if it was not a trading day."""
    p = closes_for(d)
    if not p:
        return None
    return {**p, **{k: [v, None] for k, v in index_closes_for(d).items()}}


def fo_symbols(d):
    """Stocks that have futures (F&O list) as of day d. Cached in data/fo_symbols.json."""
    path = os.path.join(DATA, "fo_symbols.json")
    cached = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            cached = json.load(f)
        if cached.get("date") == f"{d:%Y-%m-%d}":
            return cached["symbols"]
    url = f"https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_{d:%Y%m%d}_F_0000.csv.zip"
    content = fetch(url)
    if content is None:
        return cached.get("symbols", [])
    rows = list(csv.reader(io.StringIO(_csv_text(content))))
    head = [h.strip() for h in rows[0]]
    i_tp, i_sym = _col(head, "FinInstrmTp"), _col(head, "TckrSymb")
    if i_tp is None or i_sym is None:
        return cached.get("symbols", [])
    syms = sorted({r[i_sym].strip().upper() for r in rows[1:]
                   if len(r) > max(i_tp, i_sym) and r[i_tp].strip() == "STF"})
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"date": f"{d:%Y-%m-%d}", "symbols": syms}, f, indent=1)
    return syms


# ------------------------------------------------------------------ cycle
def last_tuesday(y, m):
    y, m = y + (m - 1) // 12, (m - 1) % 12 + 1          # allow m = 0 or 13
    first_next = dt.date(y + m // 12, m % 12 + 1, 1)
    last = first_next - ONE_DAY
    return last - dt.timedelta(days=(last.weekday() - 1) % 7)


def cycle_for(today):
    this_exp = last_tuesday(today.year, today.month)
    if today <= this_exp:
        return last_tuesday(today.year, today.month - 1), this_exp
    return this_exp, last_tuesday(today.year, today.month + 1)


def last_trading_day(nominal):
    d = nominal
    for _ in range(10):
        if d.weekday() < 5:
            p = prices_for(d)
            if p:
                return d, p
        d -= ONE_DAY
    raise RuntimeError(f"No bhavcopy found in the 10 days up to {nominal}")


def read_sectors():
    sectors = {}
    if os.path.exists(SECTORS_CSV):
        with open(SECTORS_CSV, encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                sym = (row.get("symbol") or "").strip().upper()
                if sym:
                    sectors[sym] = (row.get("sector") or "").strip()
    return sectors


# ------------------------------------------------------------------- main
def build(today):
    prev_expiry_nominal, expiry = cycle_for(today)
    prev_expiry, _ = last_trading_day(prev_expiry_nominal)            # actual expiry day
    clearing, clear_px = last_trading_day(prev_expiry - ONE_DAY)      # trading day before it

    dates, day_px = [], {}
    d, end = clearing + ONE_DAY, min(today, expiry)
    while d <= end:
        if d.weekday() < 5:
            p = prices_for(d)
            if p:
                dates.append(d)
                day_px[d] = p
        d += ONE_DAY

    latest = dates[-1] if dates else clearing
    sectors = read_sectors()
    if INCLUDE_ALL_FO_STOCKS or not sectors:
        symbols = sorted(set(sectors) | set(fo_symbols(latest)))
    else:
        symbols = list(sectors)          # your order from sectors.csv

    def series(sym):
        """[clearing, close day1, close day2, ...] adjusted for splits / bonuses."""
        none = [None, None]
        raw = [clear_px.get(sym, none)[0]] + [day_px[x].get(sym, none)[0] for x in dates]
        prevs = [day_px[x].get(sym, none)[1] for x in dates]
        adj = list(raw)
        for i, prev in enumerate(prevs):           # day i+1 in raw/adj
            before = raw[i]
            if prev and before and abs(prev / before - 1) > SPLIT_THRESHOLD:
                factor = prev / before               # e.g. 1:2 split -> 0.5
                for j in range(i + 1):
                    if adj[j] is not None:
                        adj[j] *= factor
        return [round(v, 2) if v is not None else None for v in adj]

    rows = []
    for s in symbols:
        sr = series(s)
        last = next((v for v in reversed(sr) if v is not None), None)
        rows.append({"symbol": s, "sector": sectors.get(s, ""),
                     "clearing": sr[0], "last": last, "closes": sr[1:]})

    return {
        "updated": dt.datetime.now(IST).strftime("%d %b %Y %H:%M IST"),
        "clearing_date": f"{clearing:%Y-%m-%d}",
        "expiry_date": f"{expiry:%Y-%m-%d}",
        "dates": [f"{x:%Y-%m-%d}" for x in dates],
        "stocks": rows,
    }


def git_push():
    def git(*args):
        return subprocess.run(["git", *args], cwd=ROOT, check=True)
    git("add", "data")
    if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=ROOT).returncode == 0:
        print("No changes to push.")
        return
    git("commit", "-m", f"Data update {dt.datetime.now(IST):%Y-%m-%d %H:%M}")
    git("pull", "--rebase")
    git("push")


def main():
    today = dt.datetime.now(IST).date()
    try:
        out = build(today)
    except NseBlocked as e:
        print("ERROR: NSE did not answer this computer/server.\n" + str(e))
        print("If this happens on GitHub Actions, run update.py --push on your own PC instead.")
        sys.exit(2)

    os.makedirs(CYCLES_DIR, exist_ok=True)
    for path in (os.path.join(DATA, "cycle.json"),
                 os.path.join(CYCLES_DIR, f"{out['expiry_date']}.json")):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(out, f, separators=(",", ":"))

    print(f"Clearing {out['clearing_date']}  ->  Expiry {out['expiry_date']}")
    print(f"{len(out['stocks'])} stocks, {len(out['dates'])} trading days: {', '.join(out['dates'])}")

    if "--push" in sys.argv:
        git_push()


if __name__ == "__main__":
    main()
