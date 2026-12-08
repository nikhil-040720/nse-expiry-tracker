#!/usr/bin/env python3
"""
NSE Expiry Tracker - data updater
=================================
Downloads NSE bhavcopies and writes data/cycle.json, which the Google Sheet
(Apps Script) reads.

Every run it works out the current expiry cycle by itself:
  * expiry      = last Tuesday of the month
  * clearing    = the previous expiry day: last trading day on or before
                  the last Tuesday (24 Nov 2026 was a holiday -> 23 Nov)
  * dates       = every trading day after clearing, up to today / current expiry
  * splits / bonuses are adjusted automatically

Usage
  python update.py           -> update data/ only (used by GitHub Actions)
  python update.py --push    -> update data/ and git commit + push (use on your PC)
"""

import csv
import datetime as dt
import io
import json
import os
import shutil
import subprocess
import sys
import time
import zipfile
from zoneinfo import ZoneInfo

import requests

# ----------------------------------------------------------------- settings
INCLUDE_ALL_FO_STOCKS = False  # False: only sectors.csv, in its order; True: + every F&O stock
# Split / bonus detection: a one-day move of more than 30% that lands within 6% of a
# standard ratio (1:2 split or 1:1 bonus = 0.5, 1:5 split = 0.2, 1:2 bonus = 0.667 ...)
SPLIT_FACTORS = [1/2, 1/3, 1/4, 1/5, 1/10, 2/3, 3/4, 4/5]
CLEARING_CSV = os.path.join(os.path.dirname(os.path.abspath(__file__)), "clearing_overrides.csv")
SPLITS_CSV = os.path.join(os.path.dirname(os.path.abspath(__file__)), "splits.csv")
INDEX_NAMES = {"NIFTY": "Nifty 50", "BANKNIFTY": "Nifty Bank"}  # sheet symbol -> NSE index name
IST = ZoneInfo("Asia/Kolkata")

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, "data")
CLOSES_DIR = os.path.join(DATA, "eod")      # {SYMBOL: [close, NSE previous close]}
OLD_CACHE_DIRS = ["closes", "bhav"]           # removed automatically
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


def parse_cm(content, day=None):
    """Bhavcopy -> {SYMBOL: [close, previous close]}. EQ series preferred.
    Returns None if the file is not a bhavcopy for `day` (NSE sometimes serves
    the previous day's file for a holiday)."""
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
    i_dt = _col(head, "TradDt", "DATE1")
    if day is not None and i_dt is not None and len(rows[1]) > i_dt:
        file_day = _parse_day(rows[1][i_dt])
        if file_day is not None and file_day != day:
            return None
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


def _parse_day(text):
    text = text.strip()
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%m-%Y", "%d%m%Y"):
        try:
            return dt.datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    return None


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
        prices = parse_cm(content, d)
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
    """Last real trading day on or before `nominal`, with its prices.
    A day whose file just repeats the previous day's prices (holiday) is skipped."""
    found = []
    d = nominal
    for _ in range(15):
        if d.weekday() < 5:
            p = prices_for(d)
            if p:
                found.append((d, p))
                if len(found) == 2:
                    break
        d -= ONE_DAY
    if not found:
        raise RuntimeError(f"No bhavcopy found in the 15 days up to {nominal}")
    if len(found) == 2 and same_as(found[0][1], found[1][1]):
        return found[1]
    return found[0]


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
def split_factor(before, after):
    """Ratio to multiply older prices by, if before -> after looks like a split/bonus."""
    if not before or not after:
        return None
    r = after / before
    if r > 0.7:
        return None
    best = min(SPLIT_FACTORS, key=lambda f: abs(r / f - 1))
    return best if abs(r / best - 1) <= 0.06 else None


def read_manual_splits():
    """Optional splits.csv: symbol,ex_date (YYYY-MM-DD),factor - for anything not detected."""
    out = {}
    if os.path.exists(SPLITS_CSV):
        with open(SPLITS_CSV, encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                try:
                    out[(row["symbol"].strip().upper(),
                         dt.date.fromisoformat(row["ex_date"].strip()))] = float(row["factor"])
                except (KeyError, ValueError):
                    continue
    return out


def read_clearing_overrides(clearing):
    """clearing_overrides.csv: clearing_date,symbol,price - your own clearing price wins."""
    out = {}
    if os.path.exists(CLEARING_CSV):
        with open(CLEARING_CSV, encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                try:
                    if dt.date.fromisoformat(row["clearing_date"].strip()) == clearing:
                        out[row["symbol"].strip().upper()] = float(row["price"])
                except (KeyError, ValueError):
                    continue
    return out


def same_as(a, b):
    """True if two days have identical closes for (almost) every stock -> a re-served file."""
    common = [s for s in a if s in b]
    if len(common) < 100:
        return False
    same = sum(1 for s in common if a[s][0] == b[s][0])
    return same / len(common) > 0.95


def build(today):
    prev_expiry_nominal, expiry = cycle_for(today)
    clearing, clear_px = last_trading_day(prev_expiry_nominal)        # actual expiry day

    dates, day_px = [], {}
    d, end = clearing + ONE_DAY, min(today, expiry)
    while d <= end:
        if d.weekday() < 5:
            p = prices_for(d)
            prev_day_px = day_px[dates[-1]] if dates else clear_px
            if p and not same_as(p, prev_day_px):
                dates.append(d)
                day_px[d] = p
        d += ONE_DAY

    latest = dates[-1] if dates else clearing
    sectors = read_sectors()
    if INCLUDE_ALL_FO_STOCKS or not sectors:
        symbols = sorted(set(sectors) | set(fo_symbols(latest)))
    else:
        symbols = list(sectors)          # your order from sectors.csv

    manual = read_manual_splits()
    clearing_fix = read_clearing_overrides(clearing)

    def series(sym):
        """[clearing, close day1, close day2, ...] adjusted for splits / bonuses."""
        none = [None, None]
        raw = [clear_px.get(sym, none)[0]] + [day_px[x].get(sym, none)[0] for x in dates]
        adj = list(raw)
        for i, x in enumerate(dates):                # raw[i] = day before x, raw[i+1] = x
            factor = manual.get((sym, x)) or split_factor(raw[i], raw[i + 1])
            if factor:
                for j in range(i + 1):
                    if adj[j] is not None:
                        adj[j] *= factor
        return [round(v, 2) if v is not None else None for v in adj]

    rows = []
    for s in symbols:
        sr = series(s)
        if s in clearing_fix:
            sr[0] = clearing_fix[s]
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

    for old in OLD_CACHE_DIRS:
        shutil.rmtree(os.path.join(DATA, old), ignore_errors=True)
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
