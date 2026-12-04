import json
import math
import sys
import datetime as dt
import pathlib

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
    if unverified:
        try:
            ai = t.income_stmt
            for col in ai.columns:
                end = col.strftime("%Y-%m-%d")
                rev = num(ai, ["Total Revenue", "Operating Revenue"], col)
                npat = num(ai, ["Net Income Common Stockholders", "Net Income"], col)
                fy = fy_label(end, cfg["fye_month"])
                if rev is not None and npat is not None and fy not in annual:
                    annual[fy] = {"fy": fy, "rev": round(rev / 1e6, 2), "np": round(npat / 1e6, 2),
                                  "tier": "Y", "src": "Yahoo auto-scan (annual)"}
        except Exception as e:
            alerts.append(f"Annual statement scan failed: {e}")
        alerts.append("All figures from Yahoo auto-scan (tier Y), not yet checked against filings. "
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
        "annual": sorted(annual.values(), key=lambda a: a["fy"])[-10:],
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
