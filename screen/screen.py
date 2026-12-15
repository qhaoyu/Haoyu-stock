"""One-off screen of every NASDAQ- and NYSE-listed common stock plus the S&P 500.

Same valuation formulas as docs/index.html (ctx()):
  EPS TTM, P/E, Graham number "IV fixed 15" = sqrt(15 x 1.5 x EPS x BVPS),
  IV follow P/E = sqrt(industry P/E x 1.5 x EPS x BVPS), intrinsic value = industry P/E x EPS,
  normalised EPS (avg annual NP / current shares, 5+ yrs) and IV fixed 15 on it,
  Graham growth EPS x (8.5 + 2g) with g = NP CAGR capped 0-15%, reverse-DCF implied g,
  drop from 6M / 1Y = (past - now) / past. All diffs vs current price.
US figures are in dollars (the dashboard shows sen/cents and divides by 100; same result).

Tiers: fundamentals from SEC XBRL company facts = A; prices from Yahoo = Y;
industry P/E (peer median by SIC code) and all ratios = D.

Filter = buy/sell rules research (project memory /buy-sell-rules-research.md), states
BUY candidate / WATCH / HOLD / TRIM-review / SELL-review.
"""
import concurrent.futures as cf
import csv
import datetime as dt
import io
import json
import math
import os
import pathlib
import re
import statistics
import sys
import time
import urllib.request
import zipfile

import pandas as pd
import yfinance as yf

ROOT = pathlib.Path(__file__).parent
OUT = ROOT / "out"
WORK = pathlib.Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "screen"
OUT.mkdir(exist_ok=True)
WORK.mkdir(parents=True, exist_ok=True)

SEC_CONTACT = os.environ.get("SEC_CONTACT_EMAIL", "").strip()
if not SEC_CONTACT:
    sys.exit("SEC_CONTACT_EMAIL secret not set; SEC requires a contact in the User-Agent.")
UA = {"User-Agent": f"Haoyu-stock screener {SEC_CONTACT}", "Accept-Encoding": "identity"}
WEB_UA = {"User-Agent": "Mozilla/5.0 (compatible; Haoyu-stock screener)"}
TODAY = dt.date.today()
GCAP, DR, TG, YRS = 15, 0.10, 0.03, 10
LOG = []


def log(*a):
    msg = " ".join(str(x) for x in a)
    print(msg, flush=True)
    LOG.append(msg)


def get(url, headers=UA, timeout=120):
    for i in range(4):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:
            if i == 3:
                raise
            log(f"retry {url}: {e}")
            time.sleep(3 * (i + 1))


def download(url, path):
    if path.exists() and path.stat().st_size > 1e6:
        return path
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=600) as r, open(path, "wb") as f:
        while True:
            b = r.read(1 << 20)
            if not b:
                break
            f.write(b)
    log(f"downloaded {url} {path.stat().st_size / 1e6:.0f} MB")
    return path


# ---------------------------------------------------------------- universe
BAD_NAME = re.compile(r"\b(warrants?|units?|rights?|preferred|notes? due|debentures?|depositary shares? representing.*preferred|"
                      r"subordinated|trust preferred|% notes|senior notes)\b", re.I)


def universe():
    tex = json.loads(get("https://www.sec.gov/files/company_tickers_exchange.json"))
    rows = [dict(zip(tex["fields"], r)) for r in tex["data"]]
    by_ticker = {r["ticker"].upper(): r for r in rows}

    # NASDAQ Trader symbol directory: drops ETFs, test issues, warrants/units/rights/preferreds
    nas = {}
    try:
        txt = get("https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt", WEB_UA).decode()
        for r in csv.DictReader(io.StringIO(txt), delimiter="|"):
            sym = (r.get("Symbol") or "").strip()
            if not sym or sym.startswith("File Creation"):
                continue
            if r.get("ETF") == "Y" or r.get("Test Issue") == "Y" or r.get("NextShares") == "Y":
                continue
            if BAD_NAME.search(r.get("Security Name", "")):
                continue
            nas[sym.upper()] = r.get("Security Name", "")
        log(f"nasdaqlisted.txt: {len(nas)} common-stock-like symbols")
    except Exception as e:
        log(f"nasdaqlisted.txt failed ({e}); using SEC exchange tag only")

    # NYSE common stocks (NASDAQ Trader otherlisted.txt, Exchange N)
    nyse = {}
    try:
        txt = get("https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt", WEB_UA).decode()
        for r in csv.DictReader(io.StringIO(txt), delimiter="|"):
            sym = (r.get("ACT Symbol") or "").strip()
            if not sym or sym.startswith("File Creation") or r.get("Exchange") != "N":
                continue
            if r.get("ETF") == "Y" or r.get("Test Issue") == "Y" or BAD_NAME.search(r.get("Security Name", "")):
                continue
            nyse[sym.upper().replace(".", "-")] = r.get("Security Name", "")
        log(f"otherlisted.txt: {len(nyse)} NYSE common-stock-like symbols")
    except Exception as e:
        log(f"otherlisted.txt failed ({e}); NYSE not added")

    # S&P 500 constituents
    spx = {}
    try:
        html = get("https://en.wikipedia.org/wiki/List_of_S%26P_500_companies", WEB_UA).decode()
        t = pd.read_html(io.StringIO(html))[0]
        for _, r in t.iterrows():
            spx[str(r["Symbol"]).upper()] = str(r.get("GICS Sector", ""))
        log(f"S&P 500 from Wikipedia: {len(spx)}")
    except Exception as e:
        log(f"Wikipedia S&P list failed ({e}); trying datasets/s-and-p-500-companies")
        txt = get("https://raw.githubusercontent.com/datasets/s-and-p-500-companies/main/data/constituents.csv", WEB_UA).decode()
        for r in csv.DictReader(io.StringIO(txt)):
            spx[r["Symbol"].upper()] = r.get("GICS Sector", "")
        log(f"S&P 500 from GitHub dataset: {len(spx)}")

    picked, missing = {}, []
    for tk, r in by_ticker.items():
        if r["exchange"] == "Nasdaq" and (not nas or tk in nas):
            picked[tk] = {"ticker": tk, "cik": int(r["cik"]), "name": r["name"], "exchange": "NASDAQ",
                          "spx": False, "gics": ""}
    for tk in nyse:
        r = by_ticker.get(tk) or by_ticker.get(tk.replace("-", "."))
        if r and r["exchange"] == "NYSE":
            key = r["ticker"].upper()
            picked.setdefault(key, {"ticker": key, "cik": int(r["cik"]), "name": r["name"], "exchange": "NYSE",
                                    "spx": False, "gics": ""})
    for tk, sec in spx.items():
        r = by_ticker.get(tk) or by_ticker.get(tk.replace(".", "-"))
        if not r:
            missing.append(tk)
            continue
        key = r["ticker"].upper()
        p = picked.setdefault(key, {"ticker": key, "cik": int(r["cik"]), "name": r["name"],
                                    "exchange": r["exchange"].upper(), "spx": True, "gics": sec})
        p["spx"], p["gics"] = True, sec
    for tk, cik in CIK_OVERRIDE.items():
        if tk in picked:
            picked[tk]["cik"] = cik
    if missing:
        log(f"S&P tickers not in SEC map: {missing}")
    # NASDAQ symbols the SEC map lacks (not SEC registrants with a ticker) are reported, not screened
    if nas:
        gone = [s for s in nas if s not in by_ticker]
        log(f"NASDAQ symbols without an SEC ticker entry (not screened): {len(gone)}")
    log(f"universe: {len(picked)} tickers ({sum(p['spx'] for p in picked.values())} S&P 500)")
    return picked, {"nasdaq_symbols": len(nas), "nyse_symbols": len(nyse), "spx": len(spx), "spx_missing": missing}


# ---------------------------------------------------------------- SEC facts
def d(s):
    return dt.date.fromisoformat(s)


def facts_rows(facts, ns, tag, unit):
    return facts.get(ns, {}).get(tag, {}).get("units", {}).get(unit) or []


ANNUAL_FORMS = ("10-K", "20-F", "40-F", "10-KT")
ALL_FORMS = ANNUAL_FORMS + ("10-Q",)


def annual_series(facts, tags, unit="USD", earliest=False):
    """{fy_end: value} for ~1-year durations in annual reports; union over tags in priority order."""
    out = {}
    for tag in tags:
        got = {}
        for r in facts_rows(facts, "us-gaap", tag, unit):
            if not str(r.get("form", "")).startswith(ANNUAL_FORMS) or "start" not in r:
                continue
            n = (d(r["end"]) - d(r["start"])).days
            if not 350 <= n <= 380:
                continue
            e = r["end"]
            if e not in got or (r["filed"] < got[e][1] if earliest else r["filed"] > got[e][1]):
                got[e] = (r["val"], r["filed"])
        for e, (v, _) in got.items():
            out.setdefault(e, v)
    # drop near-duplicate ends (52/53-week calendars, restated stubs): keep the later end
    ends = sorted(out)
    keep = {}
    for e in ends:
        if keep and (d(e) - d(max(keep))).days < 300:
            keep.pop(max(keep))
        keep[e] = out[e]
    return keep


def instant_series(facts, tags, unit="USD"):
    out = {}
    for tag in tags:
        got = {}
        for r in facts_rows(facts, "us-gaap", tag, unit):
            if not str(r.get("form", "")).startswith(ALL_FORMS) or "start" in r:
                continue
            e = r["end"]
            if e not in got or r["filed"] > got[e][1]:
                got[e] = (r["val"], r["filed"])
        for e, (v, _) in got.items():
            out.setdefault(e, v)
    return out


def ttm(facts, tags, unit="USD"):
    """Trailing 12 months = last FY + latest YTD - prior-year YTD. Picks the tag with the newest end."""
    best = None
    for tag in tags:
        durs = {}
        for r in facts_rows(facts, "us-gaap", tag, unit):
            if not str(r.get("form", "")).startswith(ALL_FORMS) or "start" not in r:
                continue
            k = (r["start"], r["end"])
            if k not in durs or r["filed"] > durs[k][1]:
                durs[k] = (r["val"], r["filed"])
        ann = [(s, e, v) for (s, e), (v, _) in durs.items() if 350 <= (d(e) - d(s)).days <= 380]
        if not ann:
            continue
        s0, e0, v0 = max(ann, key=lambda x: x[1])
        res = (e0, v0, "FY", None)
        ytd = [(s, e, v) for (s, e), (v, _) in durs.items()
               if abs((d(s) - d(e0)).days - 1) <= 7 and d(e) > d(e0) and (d(e) - d(s)).days < 350]
        if ytd:
            s1, e1, v1 = max(ytd, key=lambda x: x[1])
            n1 = (d(e1) - d(s1)).days
            prior = [v for (s, e), (v, _) in durs.items()
                     if abs((d(e) - d(e1)).days + 365) <= 10 and abs((d(e) - d(s)).days - n1) <= 10]
            if prior:
                yoy = (v1 - prior[0]) / abs(prior[0]) * 100 if prior[0] else None
                res = (e1, v0 + v1 - prior[0], "FY+YTD", yoy)
        if best is None or res[0] > best[0]:
            best = res
    return best


def dei_shares(facts):
    rows = facts.get("dei", {}).get("EntityCommonStockSharesOutstanding", {}).get("units", {}).get("shares") or []
    if not rows:
        return None, None
    last = max(rows, key=lambda r: (r["filed"], r["end"]))
    same = {}  # one value per class (dimension-free facts of the latest filing; de-dup repeats)
    for r in rows:
        if r.get("accn") == last.get("accn"):
            same[(r["end"], r["val"])] = r
    same = list(same.values())
    return float(sum(r["val"] for r in same)), last["end"]


def latest_dur(facts, tags, unit):
    best = None
    for tag in tags:
        for r in facts_rows(facts, "us-gaap", tag, unit):
            if "start" not in r or not str(r.get("form", "")).startswith(ALL_FORMS):
                continue
            if best is None or (r["end"], r["filed"]) > (best["end"], best["filed"]):
                best = r
    return best["val"] if best else None


T = {
    "np": ["NetIncomeLoss", "NetIncomeLossAvailableToCommonStockholdersBasic", "ProfitLoss"],
    "rev": ["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet",
            "RevenuesNetOfInterestExpense", "InterestAndDividendIncomeOperating"],
    "equity": ["StockholdersEquity", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"],
    "assets": ["Assets"],
    "ca": ["AssetsCurrent"],
    "cl": ["LiabilitiesCurrent"],
    "ltd": ["LongTermDebtNoncurrent", "LongTermDebt", "LongTermDebtAndCapitalLeaseObligations"],
    "debt_c": ["LongTermDebtCurrent", "DebtCurrent", "ShortTermBorrowings", "CommercialPaper"],
    "cash": ["CashAndCashEquivalentsAtCarryingValue",
             "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents", "Cash"],
    "cfo": ["NetCashProvidedByUsedInOperatingActivities",
            "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"],
    "gp": ["GrossProfit"],
    "cogs": ["CostOfRevenue", "CostOfGoodsAndServicesSold", "CostOfGoodsSold"],
    "wsh": ["WeightedAverageNumberOfDilutedSharesOutstanding", "WeightedAverageNumberOfSharesOutstandingBasic"],
    "epsd": ["EarningsPerShareDiluted", "EarningsPerShareBasic", "EarningsPerShareBasicAndDiluted"],
    "dps": ["CommonStockDividendsPerShareDeclared", "CommonStockDividendsPerShareCashPaid"],
    "opinc": ["OperatingIncomeLoss"],
    "capex": ["PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets"],
}


def fundamentals(cfj):
    facts = cfj.get("facts", {})
    if "us-gaap" not in facts:
        return {"skip": "no us-gaap facts (IFRS or non-operating filer)"}
    if not facts_rows(facts, "us-gaap", "NetIncomeLoss", "USD") and not facts_rows(facts, "us-gaap", "ProfitLoss", "USD"):
        units = set()
        for tg in ("NetIncomeLoss", "ProfitLoss"):
            units |= set(facts.get("us-gaap", {}).get(tg, {}).get("units", {}).keys())
        return {"skip": f"net income not in USD ({','.join(sorted(units)) or 'none'})"}
    f = {}
    f["np_a"] = annual_series(facts, T["np"])
    f["rev_a"] = annual_series(facts, T["rev"])
    f["cfo_a"] = annual_series(facts, T["cfo"])
    f["gp_a"] = annual_series(facts, T["gp"])
    f["cogs_a"] = annual_series(facts, T["cogs"])
    f["wsh_a"] = annual_series(facts, T["wsh"], "shares")
    f["epsd_a0"] = annual_series(facts, T["epsd"], "USD/shares", earliest=True)  # as first reported
    f["dps_a"] = annual_series(facts, T["dps"], "USD/shares")
    f["opinc_a"] = annual_series(facts, T["opinc"])
    f["capex_a"] = annual_series(facts, T["capex"])
    for k in ("equity", "assets", "ca", "cl", "ltd", "debt_c", "cash"):
        f[k + "_i"] = instant_series(facts, T[k])
    f["ttm_np"] = ttm(facts, T["np"])
    f["ttm_rev"] = ttm(facts, T["rev"])
    f["dei_sh"], f["dei_sh_end"] = dei_shares(facts)
    f["wsh_last"] = latest_dur(facts, T["wsh"], "shares")
    eps_latest = annual_series(facts, T["epsd"], "USD/shares")
    f["impl_sh"] = None
    if f["np_a"] and eps_latest:
        e = max(f["np_a"])
        if e in eps_latest and eps_latest[e] and abs(eps_latest[e]) > 0.005:
            f["impl_sh"] = f["np_a"][e] / eps_latest[e]
            if f["impl_sh"] <= 0:
                f["impl_sh"] = None
    forms = [r.get("form", "") for tg in T["np"] for r in facts_rows(facts, "us-gaap", tg, "USD")
             if str(r.get("form", "")).startswith(ANNUAL_FORMS)]
    f["annual_form"] = max(forms, key=lambda x: x) if forms else ""
    f["foreign"] = any(x.startswith(("20-F", "40-F")) for x in forms[-20:]) and not any(x.startswith("10-K") for x in forms[-20:])
    return f


def read_bulk(ciks):
    zp = download("https://www.sec.gov/Archives/edgar/daily-index/xbrl/companyfacts.zip", WORK / "companyfacts.zip")
    out = {}
    with zipfile.ZipFile(zp) as z:
        names = set(z.namelist())
        for cik in ciks:
            n = f"CIK{cik:010d}.json"
            if n not in names:
                out[cik] = {"skip": "no XBRL company facts"}
                continue
            try:
                out[cik] = fundamentals(json.loads(z.read(n)))
            except Exception as e:
                out[cik] = {"skip": f"parse error {e}"}
    log(f"company facts parsed: {sum('skip' not in v for v in out.values())} usable of {len(out)}")
    return out


def read_sic(ciks):
    zp = download("https://www.sec.gov/Archives/edgar/daily-index/bulkdata/submissions.zip", WORK / "submissions.zip")
    out = {}
    with zipfile.ZipFile(zp) as z:
        names = set(z.namelist())
        for cik in ciks:
            n = f"CIK{cik:010d}.json"
            if n in names:
                try:
                    j = json.loads(z.read(n))
                    out[cik] = (str(j.get("sic") or ""), j.get("sicDescription") or "", j.get("category") or "",
                                j.get("fiscalYearEnd") or "")
                except Exception:
                    pass
    log(f"SIC codes: {len(out)}")
    return out


# ---------------------------------------------------------------- prices
def yahoo_sym(t):
    return t.replace(".", "-")


def prices(tickers):
    out = {}
    syms = [yahoo_sym(t) for t in tickers]
    back = {yahoo_sym(t): t for t in tickers}

    def batch(chunk):
        try:
            df = yf.download(chunk, period="11y", interval="1d", auto_adjust=False, actions=True,
                             group_by="ticker", threads=True, progress=False)
        except Exception as e:
            log(f"download failed for chunk of {len(chunk)}: {e}")
            return
        for s in chunk:
            try:
                sub = df[s] if isinstance(df.columns, pd.MultiIndex) else df
                sub = sub.dropna(subset=["Close"])
                if len(sub):
                    out[back[s]] = sub[["Close", "Volume"] + (["Stock Splits"] if "Stock Splits" in sub else [])].copy()
            except Exception:
                pass

    for i in range(0, len(syms), 100):
        batch(syms[i:i + 100])
        log(f"prices {min(i + 100, len(syms))}/{len(syms)}, got {len(out)}")
        time.sleep(1)
    miss = [yahoo_sym(t) for t in tickers if t not in out]
    if miss:
        log(f"retrying {len(miss)} missing tickers")
        time.sleep(30)
        for i in range(0, len(miss), 25):
            batch(miss[i:i + 25])
            time.sleep(2)
    log(f"prices: {len(out)} of {len(tickers)}")
    return out


def price_ago(h, days):
    cutoff = h.index[-1] - pd.Timedelta(days=days)
    sub = h[h.index <= cutoff]
    return float(sub.iloc[-1]) if len(sub) else None


def price_stats(df):
    df = df.copy()
    if df.index.tz is not None:
        df.index = df.index.tz_localize(None)
    c = df["Close"]
    last_year = c[c.index >= c.index[-1] - pd.Timedelta(days=365)]
    vol = df["Volume"].fillna(0)
    s = {
        "price": float(c.iloc[-1]), "price_date": c.index[-1].strftime("%Y-%m-%d"),
        "p3m": price_ago(c, 91), "p6m": price_ago(c, 182), "p1y": price_ago(c, 365),
        "hi52": float(last_year.max()), "lo52": float(last_year.min()),
        "ma200": float(c.iloc[-200:].mean()) if len(c) >= 200 else None,
        "adtv": float((c.iloc[-60:] * vol.iloc[-60:]).mean()),
    }
    splits = df["Stock Splits"] if "Stock Splits" in df else pd.Series(dtype=float)
    splits = splits[splits.fillna(0) > 0]

    def raw_close_at(date):
        """Close on/before date, un-split-adjusted (Yahoo Close is split-adjusted)."""
        sub = c[c.index <= pd.Timestamp(date)]
        if not len(sub) or (pd.Timestamp(date) - sub.index[-1]).days > 10:
            return None
        f = 1.0
        for when, ratio in splits.items():
            if when > sub.index[-1]:
                f *= float(ratio)
        return float(sub.iloc[-1]) * f

    s["raw_close_at"] = raw_close_at
    s["splits_after"] = lambda date: math.prod(float(r) for w, r in splits.items() if w > pd.Timestamp(date))
    return s


# ---------------------------------------------------------------- metrics (dashboard ctx())
def dcf(e, g, r, tg):
    v, x = 0.0, e
    for t in range(1, YRS + 1):
        x *= 1 + g
        v += x / (1 + r) ** t
    return v + x * (1 + tg) / (r - tg) / (1 + r) ** YRS


def implied_g(p, e, r=DR, tg=TG):
    lo, hi = -0.5, 1.0
    if dcf(e, lo, r, tg) > p:
        return lo * 100
    if dcf(e, hi, r, tg) < p:
        return hi * 100
    for _ in range(60):
        m = (lo + hi) / 2
        if dcf(e, m, r, tg) > p:
            hi = m
        else:
            lo = m
    return (lo + hi) / 2 * 100


def at_or_before(series, end, max_days=10):
    """Instant value at a FY end (within a few days)."""
    best = None
    for e, v in series.items():
        gap = (d(end) - d(e)).days
        if 0 <= gap <= max_days or -max_days <= gap < 0:
            if best is None or abs(gap) < best[0]:
                best = (abs(gap), v)
    return best[1] if best else None


def latest(series):
    if not series:
        return None, None
    e = max(series)
    return e, series[e]


def debt_at(f, end):
    lt = at_or_before(f["ltd_i"], end, 0) if end else None
    cur = at_or_before(f["debt_c_i"], end, 0) if end else None
    if lt is None and cur is None:
        return None
    return (lt or 0) + (cur or 0)


def fscore(f):
    """Piotroski F-score on the last two FYs. Returns (score, tests evaluable)."""
    ends = sorted(f["np_a"])
    if len(ends) < 2:
        return None, 0
    e1, e0 = ends[-1], ends[-2]
    A = lambda e: at_or_before(f["assets_i"], e)
    a1, a0 = A(e1), A(e0)
    ni1, ni0 = f["np_a"][e1], f["np_a"][e0]
    cfo1 = f["cfo_a"].get(e1)
    sc, n = 0, 0

    def test(cond):
        nonlocal sc, n
        if cond is None:
            return
        n += 1
        sc += bool(cond)

    test(ni1 > 0)
    test(cfo1 > 0 if cfo1 is not None else None)
    test(ni1 / a1 > ni0 / a0 if a1 and a0 else None)
    test(cfo1 > ni1 if cfo1 is not None else None)
    l1 = at_or_before(f["ltd_i"], e1)
    l0 = at_or_before(f["ltd_i"], e0)
    test((l1 or 0) / a1 <= (l0 or 0) / a0 if a1 and a0 and (l1 is not None or l0 is not None) else None)
    ca1, cl1, ca0, cl0 = (at_or_before(f["ca_i"], e1), at_or_before(f["cl_i"], e1),
                          at_or_before(f["ca_i"], e0), at_or_before(f["cl_i"], e0))
    test(ca1 / cl1 > ca0 / cl0 if all([ca1, cl1, ca0, cl0]) else None)
    w1, w0 = f["wsh_a"].get(e1), f["wsh_a"].get(e0)
    test(w1 <= w0 * 1.005 if w1 and w0 else None)
    r1, r0 = f["rev_a"].get(e1), f["rev_a"].get(e0)

    def gm(e, r):
        if not r:
            return None
        if e in f["gp_a"]:
            return f["gp_a"][e] / r
        if e in f["cogs_a"]:
            return (r - f["cogs_a"][e]) / r
        return None

    g1, g0 = gm(e1, r1), gm(e0, r0)
    test(g1 > g0 if g1 is not None and g0 is not None else None)
    test(r1 / a1 > r0 / a0 if r1 and r0 and a1 and a0 else None)
    return sc, n


def compute(u, f, px, sic):
    r = {"ticker": u["ticker"], "name": u["name"], "exchange": u["exchange"], "spx": u["spx"],
         "gics": u["gics"], "cik": u["cik"]}
    r["sic"], r["sic_desc"], r["filer_cat"], _ = sic or ("", "", "", "")
    if "skip" in f:
        r["skip"] = f["skip"]
        return r
    if px is None:
        r["skip"] = "no Yahoo price"
        return r
    r.update({k: v for k, v in px.items() if k not in ("raw_close_at", "splits_after")})
    price = r["price"]

    # shares: cover-page count (all classes) if it agrees within 25% with the diluted weighted average
    # (or with shares implied by reported EPS); else the weighted average; else implied.
    dei, wsh, impl = f["dei_sh"], f["wsh_last"], f.get("impl_sh")
    ref = wsh or impl
    if dei and ref and 0.8 <= dei / ref <= 1.25:
        sh, r["shares_src"] = dei, "cover page"
    elif wsh:
        sh, r["shares_src"] = wsh, "weighted avg diluted" + (" (cover page off)" if dei else "")
    elif impl:
        sh, r["shares_src"] = impl, "implied: FY NP / reported EPS" + (" (cover page off)" if dei else "")
    else:
        sh, r["shares_src"] = dei, "cover page (unchecked)"
    if dei and ref:
        r["shares_check"] = round(dei / ref, 2)
    # EPS cross-check: our FY EPS vs reported diluted EPS (catches share-class mix-ups)
    if sh and impl and not 0.75 <= impl / sh <= 1.33:
        r["flag_shares"] = True
    if u["ticker"] in SH_MULT and sh:
        sh, r["shares_src"] = sh * SH_MULT[u["ticker"]], r["shares_src"] + f" x{SH_MULT[u['ticker']]} (class B per class A)"
        r.pop("flag_shares", None)
    r["foreign"] = f.get("foreign", False)
    # split after the share-count date (e.g. SNDK 8:1, Dec 2026): Yahoo price is post-split, SEC shares pre-split
    sh_date = f.get("dei_sh_end") if r["shares_src"].startswith("cover page") else None
    sh_date = sh_date or (f["ttm_np"][0] if f["ttm_np"] else None)
    if sh and sh_date:
        k = px["splits_after"](sh_date)
        if k and abs(k - 1) > 1e-6:
            sh *= k
            r["shares_src"] += f" x{k:g} split after {sh_date}"
    if not sh or sh <= 0:
        r["skip"] = "no share count"
        return r
    r["shares_m"] = sh / 1e6
    r["mktcap_m"] = price * sh / 1e6

    if not f["ttm_np"]:
        r["skip"] = "no annual net income"
        return r
    r["ttm_end"], ttm_np, r["ttm_basis"], r["np_ytd_yoy"] = f["ttm_np"]
    r["rev_ytd_yoy"] = f["ttm_rev"][3] if f["ttm_rev"] and f["ttm_rev"][0] == r["ttm_end"] else None
    r["ttm_np_m"] = ttm_np / 1e6
    r["ttm_rev_m"] = f["ttm_rev"][1] / 1e6 if f["ttm_rev"] and f["ttm_rev"][0] == r["ttm_end"] else None
    r["ttm_age_days"] = (TODAY - d(r["ttm_end"])).days

    eq_end, eq = latest(f["equity_i"])
    r["bs_end"] = eq_end
    eps = ttm_np / sh
    bv = eq / sh if eq is not None else None
    r["eps"], r["bvps"] = eps, bv
    r["pe"] = price / eps if eps > 0 else None
    r["roe"] = ttm_np / eq * 100 if eq and eq > 0 else None
    r["margin"] = ttm_np / (f["ttm_rev"][1]) * 100 if r["ttm_rev_m"] else None
    _, assets = latest(f["assets_i"])
    r["equity_assets"] = eq / assets if eq is not None and assets else None
    debt = debt_at(f, eq_end)
    cash = f["cash_i"].get(eq_end) if eq_end else None
    r["gearing"] = debt / eq if debt is not None and eq and eq > 0 else None
    r["net_cash_ps"] = (cash - debt) / sh if cash is not None and debt is not None else None
    ca, cl = f["ca_i"].get(eq_end), f["cl_i"].get(eq_end)
    r["current_ratio"] = ca / cl if ca and cl else None

    # annual history (last 11 FYs, as the dashboard keeps)
    ann = sorted(f["np_a"].items())[-11:]
    r["fy_n"] = len(ann)
    r["fy_first"], r["fy_last"] = (ann[0][0], ann[-1][0]) if ann else (None, None)
    r["eps_fy"] = ann[-1][1] / sh if ann else None
    r["loss_years_10"] = sum(1 for _, v in ann[-10:] if v < 0)
    r["eps_norm"] = sum(v for _, v in ann) / len(ann) / sh if len(ann) >= 5 else None
    yrs = len(ann) - 1
    r["g_hist"] = ((ann[-1][1] / ann[0][1]) ** (1 / yrs) - 1) * 100 if yrs >= 1 and ann[0][1] > 0 and ann[-1][1] > 0 else None
    r["g_used"] = max(0, min(GCAP, r["g_hist"])) if r["g_hist"] is not None else None

    # own 10-yr average P/E: FY-end price (un-split-adjusted) / diluted EPS as first reported
    pes = []
    for e, ep in sorted(f["epsd_a0"].items())[-10:]:
        rc = px["raw_close_at"](e)
        if rc and ep and ep > 0:
            pes.append(min(rc / ep, 100))
    r["pe_10y_avg"] = sum(pes) / len(pes) if len(pes) >= 5 else None
    r["pe_10y_n"] = len(pes)

    # dividend
    if f["dps_a"]:
        r["dps"] = f["dps_a"][max(f["dps_a"])]
        r["div_yield"] = r["dps"] / price * 100
    r["f_score"], r["f_tests"] = fscore(f)
    perf(r, f)
    return r


def cagr(series, yrs):
    """CAGR over `yrs` FYs ending at the latest FY (needs both ends > 0)."""
    ends = sorted(series)
    if len(ends) <= yrs:
        return None
    a, b = series[ends[-1 - yrs]], series[ends[-1]]
    if a <= 0 or b <= 0:
        return None
    return ((b / a) ** (1 / yrs) - 1) * 100


def perf(r, f):
    """Business-performance metrics from SEC annual figures (tier A inputs, D derived)."""
    rv, ni = f["rev_a"], f["np_a"]
    r["rev_cagr3"], r["rev_cagr5"] = cagr(rv, 3), cagr(rv, 5)
    r["np_cagr3"], r["np_cagr5"] = cagr(ni, 3), cagr(ni, 5)
    re_ = sorted(rv)
    if re_:
        e = re_[-1]
        r["rev_fy_m"] = rv[e] / 1e6
        r["rev_yoy"] = (rv[e] / rv[re_[-2]] - 1) * 100 if len(re_) > 1 and rv[re_[-2]] > 0 else None
        gp = f["gp_a"].get(e)
        if gp is None and e in f["cogs_a"]:
            gp = rv[e] - f["cogs_a"][e]
        r["gross_margin"] = gp / rv[e] * 100 if gp is not None and rv[e] > 0 else None
        oi = f["opinc_a"].get(e)
        r["op_margin"] = oi / rv[e] * 100 if oi is not None and rv[e] > 0 else None
        cfo, cx = f["cfo_a"].get(e), f["capex_a"].get(e)
        if cfo is not None:
            fcf = cfo - abs(cx or 0)
            r["fcf_m"] = fcf / 1e6
            r["fcf_margin"] = fcf / rv[e] * 100 if rv[e] > 0 else None
            r["capex_rev"] = abs(cx or 0) / rv[e] * 100 if rv[e] > 0 else None
        # ROIC ~ operating income x (1 - 21%) / (equity + debt - cash) at FY end
        eq = at_or_before(f["equity_i"], e)
        debt = debt_at(f, e) or 0
        cash = at_or_before(f["cash_i"], e) or 0
        ic = (eq or 0) + debt - cash
        r["roic"] = oi * 0.79 / ic * 100 if oi is not None and eq and ic > 0 else None
    # cash conversion: CFO / net income over last 3 FYs
    ends = [e for e in sorted(ni)[-3:] if e in f["cfo_a"]]
    sn = sum(ni[e] for e in ends)
    r["cfo_ni_3y"] = sum(f["cfo_a"][e] for e in ends) / sn if ends and sn > 0 else None
    # years of revenue growth in last 5
    r["rev_up_yrs5"] = sum(1 for a, b in zip(re_[-6:], re_[-5:]) if rv[b] > rv[a]) if len(re_) >= 2 else None


def industry_pe(rows):
    """Peer median P/E by SIC code: 4-digit if 5+ profitable peers, else 3-digit, else 2-digit. P/E 1-100."""
    ok = [r for r in rows if "skip" not in r and r.get("pe") and 1 <= r["pe"] <= 100 and r.get("sic")]
    groups = {}
    for r in ok:
        for n in (4, 3, 2):
            groups.setdefault((n, r["sic"][:n]), []).append(r["pe"])
    for r in rows:
        if "skip" in r or not r.get("sic"):
            continue
        for n in (4, 3, 2):
            g = groups.get((n, r["sic"][:n]), [])
            peers = [p for p in g if p != r.get("pe")] if r.get("pe") in g else g
            if len(peers) >= 5:
                r["ind_pe"] = statistics.median(peers)
                r["ind_pe_basis"] = f"SIC {r['sic'][:n]} median, {len(peers)} peers"
                break


def valuation(r):
    eps, bv, price, ipe = r.get("eps"), r.get("bvps"), r.get("price"), r.get("ind_pe")
    pos = eps is not None and eps > 0
    bvp = bv is not None and bv > 0
    r["iv15"] = math.sqrt(15 * 1.5 * eps * bv) if pos and bvp else None
    r["iv_ind_pe"] = ipe * eps if pos and ipe else None
    r["iv_follow_pe"] = math.sqrt(ipe * 1.5 * eps * bv) if pos and bvp and ipe else None
    en = r.get("eps_norm")
    r["iv15_norm"] = math.sqrt(15 * 1.5 * en * bv) if en and en > 0 and bvp else None
    r["iv_ind_pe_norm"] = ipe * en if en and en > 0 and ipe else None
    r["iv_graham_growth"] = eps * (8.5 + 2 * r["g_used"]) if pos and r.get("g_used") is not None else None
    r["iv_own_pe_10y"] = r["pe_10y_avg"] * eps if pos and r.get("pe_10y_avg") else None
    r["g_implied"] = implied_g(price, eps) if pos else None
    ivs = [v for v in (r["iv_ind_pe"], r["iv15"], r["iv_follow_pe"], r["iv15_norm"], r["iv_graham_growth"]) if v and v > 0]
    r["iv_lo"], r["iv_hi"], r["iv_n"] = (min(ivs), max(ivs), len(ivs)) if ivs else (None, None, 0)
    for k in ("iv15", "iv_ind_pe", "iv_follow_pe", "iv15_norm", "iv_ind_pe_norm", "iv_graham_growth", "iv_own_pe_10y", "iv_lo", "iv_hi"):
        r["diff_" + k] = (r[k] - price) / price * 100 if r.get(k) else None
    r["pe_minus_ind"] = r["pe"] - ipe if r.get("pe") and ipe else None
    r["drop_6m"] = (r["p6m"] - price) / r["p6m"] * 100 if r.get("p6m") else None
    r["drop_1y"] = (r["p1y"] - price) / r["p1y"] * 100 if r.get("p1y") else None
    r["ret_3m"] = (price / r["p3m"] - 1) * 100 if r.get("p3m") else None
    r["earn_ratio"] = eps / en if en and en > 0 else None
    r["mos_norm"] = (1 - price / r["iv15_norm"]) * 100 if r.get("iv15_norm") else None


SH_MULT = {"BRK-B": 1500}  # Berkshire reports Class A-equivalent shares; B = 1/1500 A
CIK_OVERRIDE = {"XOM": 34088}  # memory: SEC ticker map points XOM to a new CIK with no facts

FIN_SIC = ("60", "61", "62", "63", "64", "67")


def classify(r):
    """Buy/sell rules research states. Returns state + list of failed/passed checks."""
    if "skip" in r:
        r["state"] = "n/a"
        return
    fails, notes = [], []
    fin = r.get("sic", "")[:2] in FIN_SIC
    # data quality gates
    if r.get("ttm_age_days", 999) > 460:
        fails.append("stale filings")
    if r.get("fy_n", 0) < 5:
        fails.append("<5 yrs history")
    if r.get("flag_shares"):
        fails.append("share count mismatch")
    if r.get("foreign"):
        fails.append("foreign filer (20-F: ADR ratio/currency unchecked)")
    if r.get("sic") in ("6770", "6798", "6726", "6722"):
        fails.append("SPAC/REIT/fund (P/E not meaningful)")
    # investability (screen addition for long-term holding)
    if (r.get("mktcap_m") or 0) < 300:
        fails.append("mkt cap < $300M")
    if (r.get("adtv") or 0) < 1e6:
        fails.append("ADTV < $1M")
    # research rules
    mos = r.get("mos_norm")
    if mos is None or mos < 33:
        fails.append("MoS < 33%")
    if not (r.get("diff_iv15") is not None and r["diff_iv15"] > 0):
        fails.append("price above IV fixed 15 (TTM)")
    fs, ft = r.get("f_score"), r.get("f_tests") or 0
    if fs is None or ft < 6 or fs / ft < 7 / 9:
        fails.append(f"F-score {fs}/{ft} < 7/9")
    if not fin:
        if r.get("equity_assets") is None or r["equity_assets"] < 0.5:
            fails.append("equity < 50% of assets")
    else:
        notes.append("financial: equity/assets rule n/a")
    if r.get("loss_years_10", 99) > 2:
        fails.append(">2 loss years")
    if r.get("earn_ratio") is None or r["earn_ratio"] < 0.5:
        fails.append("TTM EPS < 0.5x normalised")
    if r.get("ma200") and r.get("ret_3m") is not None and r["price"] < r["ma200"] and r["ret_3m"] < 0:
        fails.append("falling knife (below 200d, 3m negative)")
    r["fails"] = "; ".join(fails)
    r["notes"] = "; ".join(notes)
    r["n_fails"] = len(fails)
    if not fails:
        r["state"] = "BUY candidate"
    elif fs is not None and ft >= 6 and fs <= 3:
        r["state"] = "SELL-review"
    elif mos is not None and mos <= 0:
        r["state"] = "TRIM-review"
    elif mos is not None and mos >= 15 and len(fails) <= 2:
        r["state"] = "WATCH"
    else:
        r["state"] = "HOLD"


COLS = ["rank", "ticker", "name", "exchange", "spx", "gics", "sic", "sic_desc", "state", "n_fails", "fails", "notes",
        "price", "price_date", "mktcap_m", "adtv", "eps", "eps_fy", "eps_norm", "earn_ratio", "bvps", "pe",
        "ind_pe", "ind_pe_basis", "pe_minus_ind", "pe_10y_avg", "pe_10y_n",
        "iv15", "diff_iv15", "iv_ind_pe", "diff_iv_ind_pe", "iv_follow_pe", "diff_iv_follow_pe",
        "iv15_norm", "diff_iv15_norm", "mos_norm", "iv_ind_pe_norm", "diff_iv_ind_pe_norm",
        "g_hist", "g_used", "iv_graham_growth", "diff_iv_graham_growth", "g_implied",
        "iv_own_pe_10y", "diff_iv_own_pe_10y", "iv_lo", "iv_hi", "iv_n",
        "p3m", "p6m", "p1y", "drop_6m", "drop_1y", "ret_3m", "hi52", "lo52", "ma200",
        "roe", "margin", "equity_assets", "gearing", "current_ratio", "net_cash_ps", "dps", "div_yield",
        "rev_fy_m", "rev_yoy", "rev_ytd_yoy", "np_ytd_yoy", "rev_cagr3", "rev_cagr5", "np_cagr3", "np_cagr5", "rev_up_yrs5",
        "gross_margin", "op_margin", "roic", "fcf_m", "fcf_margin", "capex_rev", "cfo_ni_3y",
        "f_score", "f_tests", "loss_years_10", "fy_n", "fy_first", "fy_last", "ttm_end", "ttm_basis", "ttm_age_days",
        "ttm_np_m", "ttm_rev_m", "bs_end", "shares_m", "shares_src", "shares_check", "foreign", "cik", "skip"]


def rnd(v):
    if isinstance(v, float):
        if math.isnan(v) or math.isinf(v):
            return None
        return round(v, 4)
    return v


def main():
    t0 = time.time()
    uni, meta = universe()
    ciks = sorted({u["cik"] for u in uni.values()})
    F = read_bulk(ciks)
    S = read_sic(ciks)
    want = [t for t, u in uni.items() if "skip" not in F.get(u["cik"], {"skip": 1})]
    log(f"fetching prices for {len(want)} tickers with usable SEC facts")
    P = prices(want)
    rows = []
    for t, u in uni.items():
        px = None
        if t in P:
            try:
                px = price_stats(P[t])
            except Exception as e:
                log(f"{t} price stats failed: {e}")
        try:
            rows.append(compute(u, F.get(u["cik"], {"skip": "no facts"}), px, S.get(u["cik"])))
        except Exception as e:
            rows.append({"ticker": t, "name": u["name"], "exchange": u["exchange"], "spx": u["spx"], "skip": f"compute error {e}"})
    stale = [r for r in rows if "skip" not in r and r.get("price_date") and (TODAY - d(r["price_date"])).days > 7]
    for r in stale:
        r["skip"] = f"price stale ({r['price_date']})"
    # one row per company: keep S&P ticker, else the most traded share class
    by_cik = {}
    for r in rows:
        if "skip" not in r:
            by_cik.setdefault(r["cik"], []).append(r)
    for lst in by_cik.values():
        if len(lst) > 1:
            lst.sort(key=lambda r: (not r["spx"], -(r.get("adtv") or 0)))
            for r in lst[1:]:
                r["skip"] = f"other share class of {lst[0]['ticker']}"
    industry_pe(rows)
    for r in rows:
        if "skip" not in r:
            valuation(r)
        classify(r)
    order = {"BUY candidate": 0, "WATCH": 1, "HOLD": 2, "TRIM-review": 3, "SELL-review": 4, "n/a": 5}
    rows.sort(key=lambda r: (order[r["state"]], r.get("n_fails", 99), -(r.get("mos_norm") or -1e9)))
    for i, r in enumerate(rows, 1):
        r["rank"] = i
    with open(OUT / "results.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=COLS, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: rnd(r.get(k)) for k in COLS})
    counts = {}
    for r in rows:
        counts[r["state"]] = counts.get(r["state"], 0) + 1
    skips = {}
    for r in rows:
        if "skip" in r:
            k = re.sub(r"\(.*\)", "", r["skip"]).strip()
            skips[k] = skips.get(k, 0) + 1
    summary = {"generated": dt.datetime.utcnow().isoformat() + "Z", "universe": len(uni), "meta": meta,
               "states": counts, "skipped": skips, "runtime_min": round((time.time() - t0) / 60, 1)}
    (OUT / "summary.json").write_text(json.dumps(summary, indent=1))
    (OUT / "log.txt").write_text("\n".join(LOG))
    log(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()
