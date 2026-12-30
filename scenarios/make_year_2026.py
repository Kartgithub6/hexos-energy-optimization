"""
make_year_2026.py
=================
Build a HEXOS year dataset from real 2026 prices.

The site stays the same. Only the prices change. Demand, PV, heat and COP are
copied hour for hour from the existing year file, so nothing about the plant
moves and any difference in the results comes from the prices alone.

    python scenarios/make_year_2026.py

By default it reads data/year_DE_2025.csv for the site, the newest
spot_DE_*.csv for day-ahead prices, and writes data/year_DE_2026.csv.

Row 0 is 1 January 00:00 UTC, so row number and hour-of-year stay the same
thing, which is what the intraday loader assumes. The file stops at the last
hour the price series covers, which is fine: io.py only asks that 't' runs
0..n-1 without gaps.

The import and export fee is read back out of the existing year file rather
than assumed, so the new file is priced on the same terms as the old one.
"""
import argparse
import datetime as dt
import glob
import os
import sys

import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
SITE_COLS = ["pv_avail", "dem_el", "dem_heat"]


def newest(pattern):
    hits = sorted(glob.glob(os.path.join(ROOT, "data", pattern)), key=os.path.getmtime)
    return hits[-1] if hits else None


def read_prices(path, year):
    """{hour of year: EUR/MWh} from a timestamp,price CSV."""
    df = pd.read_csv(path)
    tcol = next((c for c in df.columns if "time" in c.lower() or "date" in c.lower()), df.columns[0])
    pcol = next((c for c in df.columns if "price" in c.lower()), df.columns[-1])
    ts = pd.to_datetime(df[tcol], utc=True, format="mixed").dt.tz_localize(None)
    jan1 = dt.datetime(year, 1, 1)
    out = {}
    for t, v in zip(ts, pd.to_numeric(df[pcol], errors="coerce")):
        if pd.isna(v) or t.year != year:
            continue
        out[int((t - jan1).total_seconds() // 3600)] = float(v)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--site", default=None, help="existing year file to take the plant from")
    ap.add_argument("--dayahead", default=None, help="spot_DE_*.csv from fetch_netztransparenz.py")
    ap.add_argument("--year", type=int, default=2026)
    ap.add_argument("--fee", type=float, default=None,
                    help="one-way fee in EUR/kWh; read from the site file when not given")
    ap.add_argument("--out", default=None)
    a = ap.parse_args()

    site_path = a.site or os.path.join(ROOT, "data", "year_DE_2025.csv")
    da_path = a.dayahead or newest("spot_DE_*.csv")
    if not da_path:
        raise SystemExit("No data/spot_DE_*.csv found. Run fetch_netztransparenz.py --series spot first.")
    out = a.out or os.path.join(ROOT, "data", f"year_DE_{a.year}.csv")

    site = pd.read_csv(site_path, comment="#")
    print(f"site   {os.path.basename(site_path)}: {len(site)} rows, columns {list(site.columns)}")

    # the fee is whatever the existing file already uses. The CSV stores rounded
    # prices, so the gap wobbles in the last decimals; judge it with a tolerance.
    gap = (site["price_el"] - site["price_exp"]) / 2.0
    fee_med = float(gap.median())
    tol = max(1e-4, abs(fee_med) * 0.01)
    share_ok = float(((gap - fee_med).abs() <= tol).mean())
    if a.fee is not None:
        fee = a.fee
        print(f"fee    {fee:+.4f} each way (given with --fee)")
    elif share_ok >= 0.99:
        fee = round(fee_med, 6)
        print(f"fee    {fee:+.4f} each way, read from {os.path.basename(site_path)} "
              f"({share_ok:.1%} of rows agree)")
    else:
        raise SystemExit(
            f"The fee in {site_path} is not constant: only {share_ok:.1%} of rows are within "
            f"{tol:g} of {fee_med:.5f}. Pass --fee explicitly, e.g. --fee 0.015")

    # EUR/kWh or EUR/MWh? German hourly prices sit near 0.1 in one and 100 in the other
    per_kwh = site["price_el"].abs().median() < 5
    print(f"units  site prices look like EUR/{'kWh' if per_kwh else 'MWh'}")

    prices = read_prices(da_path, a.year)
    if not prices:
        raise SystemExit(f"No {a.year} prices in {da_path}")
    print(f"prices {os.path.basename(da_path)}: {len(prices)} hours of {a.year}")

    # longest run of hours starting at 1 January
    n = 0
    while n in prices:
        n += 1
    if n == 0:
        first = min(prices)
        raise SystemExit(
            f"The price series does not start at 1 January {a.year}; its first hour is "
            f"{dt.datetime(a.year,1,1) + dt.timedelta(hours=first):%Y-%m-%d %H:%M}. "
            f"Re-run the fetcher with --start {a.year}-01-01 so row 0 lines up with hour 0.")
    if n > len(site):
        n = len(site)
    last = dt.datetime(a.year, 1, 1) + dt.timedelta(hours=n - 1)
    print(f"span   rows 0..{n-1}, 1 Jan 00:00 to {last:%d %b %H:%M} UTC")
    missing_after = sorted(h for h in prices if h >= n)
    if missing_after:
        print(f"       ({len(missing_after)} later hours dropped: there is a gap at hour {n})")

    scale = 0.001 if per_kwh else 1.0
    da = [prices[h] * scale for h in range(n)]
    df = pd.DataFrame({"t": range(n)})
    df["price_el"] = [p + fee for p in da]
    df["price_exp"] = [p - fee for p in da]
    for c in SITE_COLS + (["cop"] if "cop" in site.columns else []):
        if c not in site.columns:
            raise SystemExit(f"{site_path} has no '{c}' column")
        df[c] = site[c].iloc[:n].to_numpy()

    unit = "EUR/kWh" if per_kwh else "EUR/MWh"
    header = [
        f"# HEXOS year DE {a.year} (DE-LU)",
        f"# prices : day-ahead from Netztransparenz Spotmarktpreise, hourly, {a.year}, in {unit}",
        f"# tariff : spot-linked, +/-{fee:g} {unit} one-way fee, same terms as {os.path.basename(site_path)}",
        f"# plant  : demand, PV, heat and COP copied hour-for-hour from {os.path.basename(site_path)}",
        f"# span   : row 0 = {a.year}-01-01 00:00 UTC, last row = {last:%Y-%m-%d %H:%M} UTC",
        f"# built  : {dt.date.today()} by scenarios/make_year_2026.py",
    ]
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    with open(out, "w", newline="", encoding="utf-8") as f:
        f.write("\n".join(header) + "\n")
        df.to_csv(f, index=False, float_format="%.6f")
    print(f"\nwrote {out}  ({n} rows)")

    # the repo's own loader is the test that matters
    sys.path.insert(0, os.path.join(ROOT, "src"))
    try:
        from engine.data.io import load_timeseries
        d = load_timeseries(out, const_cop=3.0)
        print(f"load_timeseries: OK, {len(d['T'])} steps, "
              f"price_el {min(d['price_el']):.4f} to {max(d['price_el']):.4f} {unit}")
    except Exception as e:
        print(f"load_timeseries rejected it: {e}")
        raise

    sep = dt.datetime(a.year, 9, 1)
    h = int((sep - dt.datetime(a.year, 1, 1)).total_seconds() // 3600)
    if h + 24 <= n:
        day = da[h:h + 24]
        print(f"\n1 September is day {h // 24}, rows {h}..{h + 23}")
        print(f"  day-ahead that day: {min(day):.4f} to {max(day):.4f} {unit}")
        print(f"\nNext:\n  python scenarios/run_intraday_value.py --data {a.year} "
              f"--start-day {h // 24 - 1} --days 3 \\\n"
              f"      --intraday data/idaep_DE_<your file>.csv --reveal 3")


if __name__ == "__main__":
    main()
