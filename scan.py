import json
import os
import math
import sys
import datetime as dt
import pathlib
import urllib.request

import pandas as pd
import yfinance as yf

ROOT = pathlib.Path(__file__).parent
MYT = dt.timezone(dt.timedelta(hours=8))
OUT = ROOT / "docs" / "data.json"
CRITICAL = []


def num(df, names, col):
    for n in names:
        if n in df.index:
            v = df.at[n, col]
            if v is not None and not (isinstance(v, float) and math.isnan(v)):
                return float(v)
    return None


def fy_label(end, fye_month):
    y, m = int(end[:4]), int(end[5:7])
    return f"FY{(y if m <= fye_month else y + 1) % 100:02d}"


def price_ago(hist, days):
    cutoff = hist.index[-1] - pd.Timedelta(days=days)
    sub = hist[hist.index <= cutoff]
    return round(float(sub.iloc[-1]), 3) if len(sub) else None


# SEC asks automated clients to name a contact email; it comes from the SEC_CONTACT_EMAIL
# Actions secret and is never stored in the repo. Without it, SEC history is skipped.
SEC_CONTACT = os.environ.get("SEC_CONTACT_EMAIL", "").strip()
SEC_UA = {"User-Agent": f"Haoyu-stock dashboard {SEC_CONTACT}", "Accept-Encoding": "identity"}
_SEC_MAP = None


def sec_get(url):
    req = urllib.request.Request(url, headers=SEC_UA)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def sec_cik(ticker):
    global _SEC_MAP
    if _SEC_MAP is None:
        d = sec_get("https://www.sec.gov/files/company_tickers.json")
        _SEC_MAP = {v["ticker"].upper(): v["cik_str"] for v in d.values()}
    return _SEC_MAP.get(ticker.upper().replace(".", "-"))


def fy_end_dates(fye_month, n, last):
    """FY end dates (last day of fye_month) for the n years up to `last` (a date)."""
    out = []
    y = last.year
    while len(out) < n:
        m1 = dt.date(y + (fye_month == 12), fye_month % 12 + 1, 1)
        end = m1 - dt.timedelta(days=1)
        if end <= last:
            out.append(end)
        y -= 1
    return sorted(out)


def sec_annual(cfg):
    """Annual figures from SEC XBRL company facts (10-K, tier A). Values in millions; dps in cents."""
    cik = cfg.get("sec_cik") or sec_cik(cfg["code"])
    if not cik:
        raise RuntimeError("ticker not in SEC list")
    facts = sec_get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json")["facts"].get("us-gaap", {})

    def series(tags, unit="USD", duration=True):
        """Union over tags: for each period end, the first tag (in priority order) that reports it."""
        out, used = {}, []
        for tag in tags:
            rows = facts.get(tag, {}).get("units", {}).get(unit)
            if not rows:
                continue
            got = {}
            for r in rows:
                if not str(r.get("form", "")).startswith("10-K"):
                    continue
                if duration:
                    if "start" not in r:
                        continue
                    days = (dt.date.fromisoformat(r["end"]) - dt.date.fromisoformat(r["start"])).days
                    if not 350 <= days <= 380:
                        continue
                elif r.get("fp") not in (None, "FY"):
                    continue
                if r["end"] not in got or r["filed"] > got[r["end"]][1]:
                    got[r["end"]] = (r["val"], r["filed"])
            new = {e: v for e, (v, _) in got.items() if e not in out}
            if new:
                out.update(new)
                used.append(tag)
        return out, "+".join(used) or None

    want = {
        "rev": (["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet",
                 "RevenuesNetOfInterestExpense"], "USD", True),
        "np": (["NetIncomeLoss", "NetIncomeLossAvailableToCommonStockholdersBasic"], "USD", True),
        "equity": (["StockholdersEquity",
                    "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"], "USD", False),
        "ca": (["AssetsCurrent"], "USD", False),
        "cl": (["LiabilitiesCurrent"], "USD", False),
        "ltd": (["LongTermDebt"], "USD", False),
        "ltdnc": (["LongTermDebtNoncurrent", "LongTermDebtAndCapitalLeaseObligations"], "USD", False),
        "ltdc": (["LongTermDebtCurrent", "DebtCurrent", "LongTermDebtAndCapitalLeaseObligationsCurrent"], "USD", False),
        "stb": (["ShortTermBorrowings", "CommercialPaper"], "USD", False),
        "capex": (["PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets"], "USD", True),
        "dps": (["CommonStockDividendsPerShareDeclared", "CommonStockDividendsPerShareCashPaid"], "USD/shares", True),
    }
    data, tags = {}, {}
    for k, (tg, unit, dur) in want.items():
        data[k], tags[k] = series(tg, unit, dur)
    rows = {}
    for end in sorted(set(data["np"]) | set(data["rev"])):
        r = {"end": end}
        for k in ("rev", "np", "equity", "ca", "cl", "capex"):
            v = data[k].get(end)
            if v is not None:
                r[k] = round(abs(v) / 1e6, 2) if k == "capex" else round(v / 1e6, 2)
        if end in data["ltd"]:  # LongTermDebt includes the current portion
            lt = data["ltd"][end]
        elif end in data["ltdnc"]:
            lt = data["ltdnc"][end] + data["ltdc"].get(end, 0)
        else:
            lt = None
        if lt is not None or end in data["stb"]:
            r["debt"] = round(((lt or 0) + data["stb"].get(end, 0)) / 1e6, 2)
        if end in data["dps"]:
            r["dps"] = round(data["dps"][end] * 100, 3)
        rows[end] = r
    if not rows:
        raise RuntimeError(f"no annual 10-K facts for CIK {cik}")
    src = "SEC 10-K XBRL (" + ", ".join(f"{k}: {v}" for k, v in tags.items() if v) + ")"
    return rows, src


def yahoo_history(t, cfg):
    """Annual figures from Yahoo (tier Y), keyed by period end. Values in millions; dps in cents/sen."""
    rows = {}

    def put(end, k, v):
        if v is not None:
            rows.setdefault(end, {"end": end})[k] = round(v, 2)

    try:
        ai = t.income_stmt
        for col in ai.columns:
            e = col.strftime("%Y-%m-%d")
            for k, names in (("rev", ["Total Revenue", "Operating Revenue"]),
                             ("np", ["Net Income Common Stockholders", "Net Income"])):
                v = num(ai, names, col)
                put(e, k, v / 1e6 if v is not None else None)
    except Exception:
        pass
    try:
        ab = t.balance_sheet
        for col in ab.columns:
            e = col.strftime("%Y-%m-%d")
            eq = num(ab, ["Stockholders Equity", "Common Stock Equity"], col)
            ca = num(ab, ["Current Assets"], col)
            cl = num(ab, ["Current Liabilities"], col)
            debt = num(ab, ["Total Debt"], col)
            lease = num(ab, ["Capital Lease Obligations"], col) or 0.0
            put(e, "equity", eq / 1e6 if eq else None)
            put(e, "ca", ca / 1e6 if ca else None)
            put(e, "cl", cl / 1e6 if cl else None)
            put(e, "debt", max(debt - lease, 0) / 1e6 if debt is not None else None)
    except Exception:
        pass
    try:
        cf = t.cashflow
        for col in cf.columns:
            e = col.strftime("%Y-%m-%d")
            cx = num(cf, ["Capital Expenditure", "Purchase Of PPE"], col)
            put(e, "capex", abs(cx) / 1e6 if cx is not None else None)
    except Exception:
        pass
    return rows


def build_history(t, cfg, seed, alerts):
    """Per-FY history: rev, np, equity, current assets/liabilities, debt, capex, DPS, FY-end price.
    Each field carries its own tier in row['t'] (A seed/SEC filing, B aggregator, Y Yahoo)."""
    fm = cfg["fye_month"]
    hist = {}

    def merge(rows, tier, src, override=False):
        for end, r in rows.items():
            fy = fy_label(end, fm)
            h = hist.setdefault(fy, {"fy": fy, "end": end, "t": {}, "s": {}})
            if not h["end"]:
                h["end"] = end
            for k, v in r.items():
                if k == "end" or v is None:
                    continue
                if override or k not in h["t"]:
                    h[k], h["t"][k], h["s"][k] = v, tier, src

    # 1. seed annual (filings / aggregator as tagged in seed) wins
    for a in seed.get("annual", []):
        end = a.get("end") or fy_end_dates(fm, 1, dt.date(2000 + int(a["fy"][2:]), fm, 28) + dt.timedelta(days=5))[0].isoformat()
        h = hist.setdefault(a["fy"], {"fy": a["fy"], "end": end, "t": {}, "s": {}})
        for k in ("rev", "np", "equity", "ca", "cl", "debt", "capex", "dps"):
            if a.get(k) is not None:
                h[k], h["t"][k], h["s"][k] = a[k], a.get("tier", "B"), a.get("src", "seed")
    # 2. SEC filings for US stocks (tier A)
    if cfg.get("country") == "US" and SEC_CONTACT:
        try:
            rows, src = sec_annual(cfg)
            merge(rows, "A", src)
        except Exception as e:
            alerts.append(f"SEC history fetch failed: {e}")
    # 3. Yahoo statements (tier Y), only fills gaps
    merge(yahoo_history(t, cfg), "Y", "Yahoo annual statements")

    # 4. DPS per FY from Yahoo dividend history; FY-end price from monthly closes
    today = dt.datetime.now(MYT).date()
    ends = fy_end_dates(fm, 10, today)
    try:
        divs = t.dividends
        if divs is not None and len(divs):
            divs.index = divs.index.tz_localize(None) if divs.index.tz is not None else divs.index
            first = divs.index[0].date()
            for end in ends:
                start = dt.date(end.year - 1, end.month, end.day) if not (end.month == 2 and end.day == 29) else dt.date(end.year - 1, 2, 28)
                if end < first:
                    continue
                v = float(divs[(divs.index.date > start) & (divs.index.date <= end)].sum()) * 100
                merge({end.isoformat(): {"dps": round(v, 3)}}, "Y", "Yahoo dividend history (by ex-date, sum over FY)")
    except Exception as e:
        alerts.append(f"Dividend history scan failed: {e}")
    try:
        mh = t.history(period="11y", interval="1mo", auto_adjust=False)["Close"].dropna()
        mh.index = mh.index.tz_localize(None) if mh.index.tz is not None else mh.index
        for fy, h in hist.items():
            end = h.get("end") or ""
            if not end:
                continue
            sub = mh[mh.index.date <= dt.date.fromisoformat(end)]
            if len(sub):
                h["px"] = round(float(sub.iloc[-1]), 3)
    except Exception as e:
        alerts.append(f"Price history scan failed: {e}")
    return sorted(hist.values(), key=lambda h: h["fy"])[-11:]


def scan(cfg, seed):
    alerts = []
    t = yf.Ticker(cfg["yahoo"])

    try:
        cur = t.fast_info["currency"]
        want = cfg.get("currency", "MYR")
        if cur and cur != want:
            raise RuntimeError(f"price currency {cur}, expected {want}")
    except KeyError:
        pass

    hist = t.history(period="13mo", auto_adjust=False)["Close"].dropna()
    if hist.empty:
        raise RuntimeError("no price data")
    last_year = hist[hist.index >= hist.index[-1] - pd.Timedelta(days=365)]

    unverified = seed.get("unverified", False)
    quarters = {q["end"]: dict(q) for q in seed.get("quarters", [])}
    try:
        qi = t.quarterly_income_stmt
        for col in qi.columns:
            end = col.strftime("%Y-%m-%d")
            rev = num(qi, ["Total Revenue", "Operating Revenue"], col)
            npat = num(qi, ["Net Income Common Stockholders", "Net Income"], col)
            if rev is None or npat is None:
                continue
            rev, npat = rev / 1e6, npat / 1e6
            if end in quarters:
                q = quarters[end]
                for key, val in (("np", npat), ("rev", rev)):
                    if abs(q[key] - val) > max(0.5, abs(q[key]) * 0.05):
                        alerts.append(f"{end}: Yahoo {key} {val:.2f}m vs recorded {q[key]:.2f}m. Check filing.")
            else:
                quarters[end] = {
                    "end": end, "rev": round(rev, 2), "np": round(npat, 2),
                    "tier": "Y", "src": "Yahoo auto-scan",
                }
                if not unverified:
                    alerts.append(f"New quarter {end} found by auto-scan. Verify against the filing, then add to seed.")
    except Exception as e:
        alerts.append(f"Statement scan failed: {e}")

    qs = sorted(quarters.values(), key=lambda q: q["end"])

    bs = dict(seed.get("balance") or {"asof": ""})
    try:
        qb = t.quarterly_balance_sheet
        col = qb.columns[0]
        asof = col.strftime("%Y-%m-%d")
        if asof > bs["asof"]:
            eq = num(qb, ["Stockholders Equity", "Common Stock Equity"], col)
            cash = num(qb, ["Cash And Cash Equivalents",
                            "Cash Cash Equivalents And Short Term Investments"], col) or 0.0
            debt = num(qb, ["Total Debt"], col) or 0.0
            lease = num(qb, ["Capital Lease Obligations"], col) or 0.0
            sh = num(qb, ["Ordinary Shares Number", "Share Issued"], col)
            if eq and sh:
                bs = {
                    "asof": asof, "shares": sh / 1e6, "naps": eq / sh,
                    "cash": cash / 1e6, "debt": max(debt - lease, 0) / 1e6,
                    "tier": "Y", "src": "Yahoo auto-scan",
                }
                if not unverified:
                    alerts.append(f"Balance sheet updated to {asof} by auto-scan. Verify against filing.")
    except Exception as e:
        alerts.append(f"Balance sheet scan failed: {e}")

    if "shares" not in bs:
        raise RuntimeError("no balance sheet in seed or Yahoo")

    annual = {a["fy"]: a for a in seed.get("annual", [])}
    history = build_history(t, cfg, seed, alerts)
    for h in history:
        if h["fy"] in annual or h.get("rev") is None or h.get("np") is None:
            continue
        tier = h["t"]["np"] if h["t"]["np"] == h["t"]["rev"] else "Y"
        annual[h["fy"]] = {"fy": h["fy"], "rev": h["rev"], "np": h["np"], "tier": tier, "src": h["s"]["np"]}
    if unverified:
        alerts.append("Quarterly figures from Yahoo auto-scan (tier Y), not yet checked against filings. "
                      f"Ask Claude to verify {cfg.get('short', cfg['code'])} to move them to tier A.")
    by_fy = {}
    for q in qs:
        by_fy.setdefault(fy_label(q["end"], cfg["fye_month"]), []).append(q)
    for fy, lst in by_fy.items():
        if len(lst) == 4 and fy not in annual:
            annual[fy] = {
                "fy": fy,
                "rev": round(sum(q["rev"] for q in lst), 2),
                "np": round(sum(q["np"] for q in lst), 2),
                "tier": "D" if all(q["tier"] != "Y" for q in lst) else "Y",
                "src": "Sum of 4 quarters",
            }

    last4 = qs[-4:]
    ttm_np = sum(q["np"] for q in last4)
    ttm_rev = sum(q["rev"] for q in last4)
    sh = bs["shares"]
    equity = bs["naps"] * sh
    cash, debt = bs.get("cash"), bs.get("debt")
    net_cash = cash - debt if cash is not None and debt is not None else None
    metrics = {
        "eps_ttm_sen": round(ttm_np / sh * 100, 3),
        "ttm_np": round(ttm_np, 2),
        "ttm_rev": round(ttm_rev, 2),
        "naps": round(bs["naps"], 3),
        "net_cash": round(net_cash, 1) if net_cash is not None else None,
        "net_cash_ps": round(net_cash / sh, 3) if net_cash is not None else None,
        "gearing": round(debt / equity, 3) if debt is not None else None,
        "roe": round(ttm_np / equity * 100, 2),
        "margin": round(ttm_np / ttm_rev * 100, 2),
    }

    return {
        **cfg,
        "price": round(float(hist.iloc[-1]), 3),
        "price_date": hist.index[-1].strftime("%Y-%m-%d"),
        "p3m": price_ago(hist, 91),
        "p6m": price_ago(hist, 182),
        "p1y": price_ago(hist, 365),
        "hi52": round(float(last_year.max()), 3),
        "lo52": round(float(last_year.min()), 3),
        "quarters": qs[-8:],
        "annual": sorted(annual.values(), key=lambda a: a["fy"])[-11:],
        "history": history,
        "balance": bs,
        "price_tier": "B",
        "price_src": "Yahoo Finance daily close",
        "dps_fy": seed.get("dps_fy"),
        "dps_prev": seed.get("dps_prev"),
        "naps_prev": seed.get("naps_prev"),
        "ratios": seed.get("ratios", {}),
        "analyst_tp": seed.get("analyst_tp", []),
        "industry_pe": seed.get("industry_pe"),
        "flags": seed.get("flags", []),
        "unverified": unverified,
        "metrics": metrics,
        "alerts": alerts,
    }


def validate(s, prev, seed_shares):
    warn, crit = [], []
    today = dt.datetime.now(MYT).date()

    age = (today - dt.date.fromisoformat(s["price_date"])).days
    if age > 4:
        crit.append(f"Price stale: last close {s['price_date']} ({age} days). Suspended or feed lag?")

    if prev and prev.get("price") and prev["price_date"] != s["price_date"]:
        if abs(s["price"] / prev["price"] - 1) > 0.30:
            crit.append(f"Price jump {prev['price']} -> {s['price']} held back. Confirm manually.")
            s["price"], s["price_date"] = prev["price"], prev["price_date"]

    qs = s["quarters"]
    for q in qs:
        if q["rev"] <= 0:
            crit.append(f"{q['end']}: revenue <= 0. Data error.")
        elif abs(q["np"]) > q["rev"]:
            crit.append(f"{q['end']}: |profit| > revenue. Likely unit error.")

    for a, b in zip(qs, qs[1:]):
        gap = (dt.date.fromisoformat(b["end"]) - dt.date.fromisoformat(a["end"])).days
        if not 85 <= gap <= 97:
            warn.append(f"Quarter gap {a['end']} -> {b['end']} ({gap} days). Missing or mislabelled quarter.")

    if seed_shares and abs(s["balance"]["shares"] / seed_shares - 1) > 0.01:
        warn.append("Share count changed >1%. Bonus/split/placement? Rebase history before trusting EPS.")

    s["provisional"] = any(q["tier"] == "Y" for q in qs[-4:])
    s["alerts"] += crit + warn
    if crit:
        CRITICAL.append(f"{s['code']}: " + "; ".join(crit))
    return s


def main():
    cfgs = json.loads((ROOT / "stocks.json").read_text())
    prev = json.loads(OUT.read_text()) if OUT.exists() else {"stocks": []}
    prev_by = {s["code"]: s for s in prev["stocks"]}
    now = dt.datetime.now(MYT)
    out = {
        "generated": now.strftime("%Y-%m-%d %H:%M MYT"),
        "generated_iso": now.isoformat(),
        "stocks": [],
    }
    for c in cfgs:
        seed = json.loads((ROOT / "data" / "seed" / f"{c['code']}.json").read_text())
        try:
            s = scan(c, seed)
            out["stocks"].append(validate(s, prev_by.get(c["code"]), (seed.get("balance") or {}).get("shares")))
        except Exception as e:
            CRITICAL.append(f"{c['code']}: scan failed: {e}")
            old = prev_by.get(c["code"])
            if old:
                old["alerts"] = [f"Scan failed {out['generated']}: {e}. Showing last good data."]
                out["stocks"].append(old)
    tmp = OUT.with_suffix(".tmp")
    tmp.write_text(json.dumps(out, indent=1, allow_nan=False))
    tmp.replace(OUT)
    if CRITICAL:
        print("\n".join(CRITICAL))
        sys.exit(1)


if __name__ == "__main__":
    main()
