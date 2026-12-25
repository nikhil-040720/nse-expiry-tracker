#!/usr/bin/env python3
"""
NSE Expiry Tracker - data updater  (v2: several months + OI + volume)
=====================================================================
Downloads NSE bhavcopies and writes the files the Google Sheet reads:

  data/cycle.json    the running expiry cycle (tab "Expiry Tracker")
  data/months.json   the last MONTHS_TO_SHOW cycles + behaviour of every stock
                     (tabs "Oct 2026", "Nov 2026" ... and "3-Month Compare")

Every run it works out the cycles by itself:
  * expiry   = last Tuesday of the month (or the trading day before a holiday)
  * clearing = closing price on the previous expiry day
  * dates    = every trading day after clearing, up to today / that expiry
  * splits and bonuses are adjusted automatically, using the lot-size change in
    NSE's F&O bhavcopy (exact ratio) or, for other stocks, the size of the price gap

Usage
  python update.py           -> update data/ only (used by GitHub Actions)
  python update.py --push    -> update data/ and git commit + push (use on your PC)
"""

import csv
import datetime as dt
import io
import json
import math
import os
import shutil
import subprocess
import sys
import time
import zipfile
from zoneinfo import ZoneInfo

import requests

# ----------------------------------------------------------------- settings
MONTHS_TO_SHOW = 3             # running month + the ones before it
INCLUDE_ALL_FO_STOCKS = False  # False: only sectors.csv, in its order; True: + every F&O stock
INDEX_NAMES = {"NIFTY": "Nifty 50", "BANKNIFTY": "Nifty Bank"}  # sheet symbol -> NSE index name
HISTORY_BUDGET_SECONDS = 9 * 60  # older months are filled in over several runs if NSE is slow
IST = ZoneInfo("Asia/Kolkata")

# used only when the F&O file cannot tell the ratio (stock not in F&O)
SPLIT_FACTORS = [1/2, 1/3, 1/4, 1/5, 1/10, 1/20, 2/3, 3/4, 4/5]

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, "data")
SECTORS_CSV = os.path.join(ROOT, "sectors.csv")
SPLITS_CSV = os.path.join(ROOT, "splits.csv")
CLEARING_CSV = os.path.join(ROOT, "clearing_overrides.csv")
OLD_CACHE_DIRS = ["closes", "bhav"]           # removed automatically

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


class OutOfTime(Exception):
    """The time budget for filling in older months is used up."""


# ------------------------------------------------------------ small helpers
def load_json(*path):
    p = os.path.join(DATA, *path)
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    return None


def save_json(obj, *path):
    p = os.path.join(DATA, *path)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(obj, f, separators=(",", ":"))


def now_ist():
    return dt.datetime.now(IST)


def _num(text):
    try:
        v = float(str(text).strip())
        return v if math.isfinite(v) else None
    except ValueError:
        return None


# ---------------------------------------------------------------- download
_session = None
_deadline = None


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
    if _deadline and time.time() > _deadline:
        raise OutOfTime()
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


def read_table(content):
    """CSV or zipped CSV bytes -> (header, rows); (None, None) if it is not a table."""
    try:
        if content[:2] == b"PK":
            with zipfile.ZipFile(io.BytesIO(content)) as z:
                content = z.read(z.namelist()[0])
        rows = list(csv.reader(io.StringIO(content.decode("utf-8", "replace"))))
    except (zipfile.BadZipFile, csv.Error):
        return None, None
    if len(rows) < 2:
        return None, None
    return [h.strip() for h in rows[0]], rows[1:]


def _col(head, *names):
    for n in names:
        if n in head:
            return head.index(n)
    return None


def _parse_day(text):
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%m-%Y", "%d%m%Y"):
        try:
            return dt.datetime.strptime(text.strip(), fmt).date()
        except ValueError:
            pass
    return None


# ------------------------------------------------------- stock closing prices
def parse_cm(content, day=None):
    """Cash bhavcopy -> {SYMBOL: [close, previous close, volume]}. EQ series preferred.
    None if the file is not a bhavcopy for `day` (NSE can re-serve an older file)."""
    head, rows = read_table(content)
    if head is None:
        return None
    i_sym, i_ser = _col(head, "TckrSymb", "SYMBOL"), _col(head, "SctySrs", "SERIES")
    i_cls, i_prv = _col(head, "ClsPric", "CLOSE_PRICE"), _col(head, "PrvsClsgPric", "PREV_CLOSE")
    i_vol, i_dt = _col(head, "TtlTradgVol", "TTL_TRD_QNTY"), _col(head, "TradDt", "DATE1")
    if i_sym is None or i_cls is None:
        return None
    if day is not None and i_dt is not None and len(rows[0]) > i_dt:
        file_day = _parse_day(rows[0][i_dt])
        if file_day is not None and file_day != day:
            return None
    eq, other = {}, {}
    for row in rows:
        if len(row) <= max(i_sym, i_cls):
            continue
        sym, close = row[i_sym].strip().upper(), _num(row[i_cls])
        if not sym or close is None:
            continue
        rec = [close,
               _num(row[i_prv]) if i_prv is not None and len(row) > i_prv else None,
               _num(row[i_vol]) if i_vol is not None and len(row) > i_vol else None]
        if (row[i_ser].strip().upper() if i_ser is not None else "EQ") == "EQ":
            eq[sym] = rec
        else:
            other.setdefault(sym, rec)
    for s, rec in other.items():
        eq.setdefault(s, rec)
    return eq or None


def cm_urls(d):
    return [
        f"https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_{d:%Y%m%d}_F_0000.csv.zip",
        f"https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{d:%d%m%Y}.csv",
    ]


def closes_for(d):
    """{SYMBOL: [close, prev close, volume]} for one day, or None if no trading."""
    key = f"{d:%Y-%m-%d}"
    cached = load_json("eod", key + ".json")
    if cached and len(next(iter(cached.values()))) >= 3:
        return cached
    if key in (load_json("holidays.json") or []):
        return None
    try:
        for url in cm_urls(d):
            content = fetch(url)
            prices = parse_cm(content, d) if content else None
            if prices:
                save_json(prices, "eod", key + ".json")
                return prices
    except (NseBlocked, OutOfTime):
        if cached:              # older copy without volume is still good for prices
            return cached
        raise
    if cached:
        return cached
    if (now_ist().date() - d).days > 7:     # certainly a holiday: don't ask again
        save_json(sorted(set((load_json("holidays.json") or []) + [key])), "holidays.json")
    return None


def index_closes_for(d):
    key = f"{d:%Y-%m-%d}"
    cached = load_json("index_closes", key + ".json")
    if cached:
        return cached
    content = fetch(f"https://nsearchives.nseindia.com/content/indices/ind_close_all_{d:%d%m%Y}.csv")
    head, rows = read_table(content) if content else (None, None)
    if head is None:
        return {}
    i_name, i_cls = _col(head, "Index Name"), _col(head, "Closing Index Value")
    if i_name is None or i_cls is None:
        return {}
    by_name = {r[i_name].strip().upper(): _num(r[i_cls]) for r in rows if len(r) > max(i_name, i_cls)}
    out = {s: by_name[n.upper()] for s, n in INDEX_NAMES.items() if by_name.get(n.upper()) is not None}
    if out:
        save_json(out, "index_closes", key + ".json")
    return out


def prices_for(d):
    """Stocks + indices for one day, or None if it was not a trading day."""
    p = closes_for(d)
    if not p:
        return None
    return {**p, **{k: [v, None, None] for k, v in index_closes_for(d).items()}}


# ------------------------------------------------------ futures open interest
def parse_fo(content, day=None):
    """F&O bhavcopy -> {SYMBOL: [[expiry, open interest (shares), lot size], ...]} for futures."""
    head, rows = read_table(content)
    if head is None:
        return None
    cols = [_col(head, n) for n in ("FinInstrmTp", "TckrSymb", "XpryDt", "OpnIntrst", "NewBrdLotQty", "TradDt")]
    if None in cols:
        return None
    i_tp, i_sym, i_exp, i_oi, i_lot, i_dt = cols
    if day is not None and _parse_day(rows[0][i_dt]) != day:
        return None
    out = {}
    for r in rows:
        if len(r) > max(cols) and r[i_tp].strip() in ("STF", "IDF"):
            exp = _parse_day(r[i_exp])
            if exp:
                out.setdefault(r[i_sym].strip().upper(), []).append(
                    [f"{exp:%Y-%m-%d}", _num(r[i_oi]) or 0, _num(r[i_lot]) or 0])
    for v in out.values():
        v.sort()
    return out or None


def futures_for(d):
    """Futures OI for one day. {} when unavailable - the tracker works without it."""
    key = f"{d:%Y-%m-%d}"
    cached = load_json("fo", key + ".json")
    if cached:
        return cached
    try:
        content = fetch("https://nsearchives.nseindia.com/content/fo/"
                        f"BhavCopy_NSE_FO_0_0_0_{d:%Y%m%d}_F_0000.csv.zip")
    except NseBlocked:
        return {}
    out = parse_fo(content, d) if content else None
    if out:
        save_json(out, "fo", key + ".json")
    return out or {}


# ------------------------------------------------------------------ calendar
def last_tuesday(y, m):
    y, m = y + (m - 1) // 12, (m - 1) % 12 + 1          # allows m = 0, -1, 13 ...
    last = dt.date(y + m // 12, m % 12 + 1, 1) - ONE_DAY
    return last - dt.timedelta(days=(last.weekday() - 1) % 7)


def cycles_for(today, count):
    """[(previous expiry, expiry), ...] newest first, using nominal last Tuesdays."""
    m = today.month if today <= last_tuesday(today.year, today.month) else today.month + 1
    return [(last_tuesday(today.year, m - k - 1), last_tuesday(today.year, m - k)) for k in range(count)]


def same_as(a, b):
    """True if two days have identical closes for (almost) every stock -> a re-served file."""
    common = [s for s in a if s in b]
    if len(common) < 100:
        return False
    return sum(1 for s in common if a[s][0] == b[s][0]) / len(common) > 0.95


def last_trading_day(nominal):
    """Last real trading day on or before `nominal`, with its prices."""
    found, d = [], nominal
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


# ------------------------------------------------------ your own input files
def read_sectors():
    sectors = {}
    if os.path.exists(SECTORS_CSV):
        with open(SECTORS_CSV, encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                sym = (row.get("symbol") or "").strip().upper()
                if sym:
                    sectors[sym] = (row.get("sector") or "").strip()
    return sectors


def read_manual_splits():
    """splits.csv: symbol,ex_date (YYYY-MM-DD),factor - always wins over detection."""
    out = {}
    if os.path.exists(SPLITS_CSV):
        with open(SPLITS_CSV, encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                try:
                    out[(row["symbol"].strip().upper(),
                         dt.date.fromisoformat(row["ex_date"].strip()))] = float(row["factor"])
                except (KeyError, ValueError, AttributeError):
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
                except (KeyError, ValueError, AttributeError):
                    continue
    return out


# ---------------------------------------------------------- splits / bonuses
def split_factor(before, after, fo_before=None, fo_after=None):
    """What older prices must be multiplied by, if before -> after is a split / bonus."""
    if not before or not after:
        return None
    r = after / before
    if r > 0.87:
        return None
    if fo_before and fo_after:
        old = {e: lot for e, _, lot in fo_before}
        ratios = [lot / old[e] for e, _, lot in fo_after if old.get(e) and lot]
        if ratios:
            k = max(set(ratios), key=ratios.count)
            if k >= 1.2 and 0.7 <= r * k <= 1.4:
                return 1 / k          # e.g. Bosch 23-Dec-2026: lot 25 -> 500, factor 0.05
            return None               # an F&O stock with the same lot: a real fall
    if r > 0.7:
        return None
    best = min(SPLIT_FACTORS, key=lambda f: abs(r / f - 1))
    return best if abs(r / best - 1) <= 0.06 else None


# --------------------------------------------------- behaviour of each stock
def behaviour(closes, clearing):
    """Plain-word label for how a stock moved around its clearing price."""
    if not clearing:
        return ""
    side = [1 if c > clearing else -1 for c in closes if c is not None and c != clearing]
    n = len(side)
    if n < 5:
        return "Too early"
    above = side.count(1) / n
    if above == 1:
        return "Always above"
    if above == 0:
        return "Always below"
    if above >= 0.85:
        return "Mostly above"
    if above <= 0.15:
        return "Mostly below"
    k = max(3, math.ceil(n * 0.2))
    start, end = side[:k].count(1) / k, side[-k:].count(1) / k
    if start >= 0.6 and end <= 0.34:
        return "Up, then fell below"
    if start <= 0.4 and end >= 0.66:
        return "Down, then rose above"
    return "Choppy"


def add_reasons(stocks):
    """Split each stock's move into whole market + its sector + the stock itself."""
    real = [s for s in stocks if s["symbol"] not in INDEX_NAMES and s.get("move") is not None]
    if not real:
        return
    market = sum(s["move"] for s in real) / len(real)
    groups = {}
    for s in real:
        groups.setdefault((s["sector"] or "-").upper(), []).append(s["move"])
    for s in real:
        g = groups[(s["sector"] or "-").upper()]
        sector = sum(g) / len(g)
        parts = {"Whole market": market, "Sector": sector - market, "Stock's own move": s["move"] - sector}
        sign = 1 if s["move"] >= 0 else -1
        s["reason"] = max(parts, key=lambda k: parts[k] * sign)


# ---------------------------------------------------------------- one cycle
def build_cycle(prev_nominal, expiry_nominal, today):
    clearing, clear_px = last_trading_day(prev_nominal)
    dates, px = [], {}
    d, end = clearing + ONE_DAY, min(today, expiry_nominal)
    while d <= end:
        if d.weekday() < 5:
            p = prices_for(d)
            if p and not same_as(p, px[dates[-1]] if dates else clear_px):
                dates.append(d)
                px[d] = p
        d += ONE_DAY
    days = [clearing] + dates
    px[clearing] = clear_px
    fut = {x: futures_for(x) for x in days}

    finished = today > expiry_nominal
    expiry = dates[-1] if finished and dates else expiry_nominal
    left = 0 if finished else sum(1 for i in range(1, (expiry_nominal - days[-1]).days + 1)
                                  if (days[-1] + i * ONE_DAY).weekday() < 5)
    # OI is read before the last 2 sessions, when positions are only being closed / rolled over
    oi_at = len(days) - 1 - max(0, 2 - left)

    sectors = read_sectors()
    symbols = list(sectors)
    if INCLUDE_ALL_FO_STOCKS or not symbols:
        symbols = sorted(set(sectors) | (set(fut[days[-1]]) - set(INDEX_NAMES)))
    manual, clearing_fix = read_manual_splits(), read_clearing_overrides(clearing)
    clear_key = f"{clearing:%Y-%m-%d}"
    none = [None, None, None]

    stocks = []
    for s in symbols:
        recs = [px[x].get(s, none) for x in days]
        price = [r[0] for r in recs]
        vol = [r[2] if len(r) > 2 else None for r in recs]
        futs = [fut[x].get(s) for x in days]
        oi = [sum(o for e, o, _ in f if e > clear_key) if f else None for f in futs]
        for i in range(1, len(days)):
            k = manual.get((s, days[i])) or split_factor(price[i - 1], recs[i][0], futs[i - 1], futs[i])
            if k:
                for j in range(i):
                    price[j] = price[j] * k if price[j] is not None else None
                    vol[j] = vol[j] / k if vol[j] is not None else None
                    oi[j] = oi[j] / k if oi[j] is not None else None
        price = [round(v, 2) if v is not None else None for v in price]
        clear = clearing_fix.get(s, price[0])
        closes = price[1:]
        last = next((v for v in reversed(closes) if v is not None), clear)
        up = down = 0
        for i in range(1, len(days)):
            if vol[i] and price[i] is not None and price[i - 1] is not None:
                up, down = up + vol[i] * (price[i] > price[i - 1]), down + vol[i] * (price[i] <= price[i - 1])
        known = [c for c in closes if c is not None]
        stocks.append({
            "symbol": s, "sector": sectors.get(s, ""), "clearing": clear, "last": last, "closes": closes,
            "behaviour": behaviour(closes, clear),
            "above": sum(1 for c in known if clear and c > clear), "days": len(known),
            "move": round(last / clear - 1, 4) if clear and last and known else None,
            "oi_change": round(oi[oi_at] / oi[0] - 1, 4) if oi_at > 0 and oi[0] and oi[oi_at] is not None else None,
            "up_volume": round(up / (up + down), 4) if up + down else None,
            "reason": "",
        })
    add_reasons(stocks)
    return {
        "label": f"{expiry_nominal:%b %Y}",
        "updated": now_ist().strftime("%d %b %Y %H:%M IST"),
        "clearing_date": clear_key,
        "expiry_date": f"{expiry:%Y-%m-%d}",
        "finished": finished,
        "dates": [f"{x:%Y-%m-%d}" for x in dates],
        "stocks": stocks,
    }


# -------------------------------------------------------------------- main
def git_push():
    def git(*args):
        return subprocess.run(["git", *args], cwd=ROOT, check=True)
    git("add", "data")
    if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=ROOT).returncode == 0:
        print("No changes to push.")
        return
    git("commit", "-m", f"Data update {now_ist():%Y-%m-%d %H:%M}")
    git("pull", "--rebase")
    git("push")


def describe(c):
    print(f"{c['label']}: clearing {c['clearing_date']} -> expiry {c['expiry_date']}, "
          f"{len(c['dates'])} trading days, {len(c['stocks'])} stocks")


def main():
    global _deadline
    today = now_ist().date()
    cycles = cycles_for(today, MONTHS_TO_SHOW)
    try:
        current = build_cycle(*cycles[0], today)
    except NseBlocked as e:
        print("ERROR: NSE did not answer this computer/server.\n" + str(e))
        print("If this happens on GitHub Actions, run update.py --push on your own PC instead.")
        sys.exit(2)
    for old in OLD_CACHE_DIRS:
        shutil.rmtree(os.path.join(DATA, old), ignore_errors=True)
    save_json(current, "cycle.json")
    save_json(current, "cycles", current["expiry_date"] + ".json")
    describe(current)

    # Older months. A problem here never stops the running month: whatever was
    # downloaded is kept, and the next run carries on from there.
    months = [current]
    known = {m["label"]: m for m in (load_json("months.json") or {}).get("months", [])}
    _deadline = time.time() + HISTORY_BUDGET_SECONDS
    for prev_nominal, expiry_nominal in cycles[1:]:
        try:
            m = build_cycle(prev_nominal, expiry_nominal, today)
            save_json(m, "cycles", m["expiry_date"] + ".json")
            describe(m)
            months.append(m)
        except (NseBlocked, OutOfTime, RuntimeError) as e:
            label = f"{expiry_nominal:%b %Y}"
            print(f"NOTE: {label} is not complete yet ({type(e).__name__}); the next run will continue.")
            if label in known:
                months.append(known[label])
    save_json({"updated": current["updated"], "months": months[::-1]}, "months.json")  # oldest first

    if "--push" in sys.argv:
        git_push()


if __name__ == "__main__":
    main()
