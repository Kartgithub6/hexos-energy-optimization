"""
fetch_entsoe.py
===============
Intraday (and day-ahead) prices for DE-LU from the ENTSO-E Transparency
Platform, for the intraday experiment.

Needs the environment variable ENTSOE_API_TOKEN. Only downloads public data.

Step 1, look before you download. For one delivery day, ask for every variant
and print what comes back: how many series, their sequence numbers, resolution,
which hours they cover and how far they sit from the day-ahead price.

    python scenarios/fetch_entsoe.py --probe 2025-07-01

Step 2, download a year of the series you picked:

    python scenarios/fetch_entsoe.py --year 2025 --sequence 1
        -> data/intraday_DE_2025_seq1.csv   (timestamp_utc, price_eur_mwh)

Then run the experiment on it:

    python scenarios/run_intraday_value.py --data 2025 --intraday data/intraday_DE_2025_seq1.csv

The year is fetched in UTC (1 Jan 00:00 to 1 Jan 00:00 UTC), the same way the
HEXOS year files count hours.
"""
import _paths  # noqa

import argparse
import os
import sys
from datetime import datetime, timedelta, timezone

import pandas as pd

from engine.data.entsoe import EntsoeError, fetch_prices, parse_a44, request_a44, token

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def describe(label, series, da):
    if not series:
        print(f"  {label:24s} no data")
        return
    for s in series:
        p = s["prices"]
        diff = ""
        if da is not None and len(p):
            both = pd.concat([p.rename("x"), da.rename("da")], axis=1).dropna()
            if len(both):
                diff = f"  mean |x - DA| {(both.x - both.da).abs().mean():6.1f}"
        print(f"  {label:24s} seq {str(s['sequence']):4s} {s['resolution']:5s} "
              f"{len(p):3d} values  {p.index.min():%d %b %H:%M} .. {p.index.max():%H:%M} UTC  "
              f"mean {p.mean():7.2f} EUR/MWh{diff}")


def probe(day):
    start = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
    end = start + timedelta(days=1)
    print(f"ENTSO-E A44, DE-LU, {start:%Y-%m-%d} 00:00 to 24:00 UTC\n")
    da = parse_a44(request_a44(start, end, "day-ahead"))
    describe("day-ahead (A01)", da, None)
    da_main = next((s["prices"] for s in da if s["sequence"] in (None, 1)), None)
    for seq in (None, 1, 2, 3, 4):
        label = "intraday (A07)" + ("" if seq is None else f" seq={seq}")
        try:
            describe(label, parse_a44(request_a44(start, end, "intraday", seq)), da_main)
        except EntsoeError as e:
            print(f"  {label:24s} {e}")
    print("\nWhat to look for: IDA1 and IDA2 cover the whole delivery day; IDA3 only the"
          "\nafternoon and evening (12:00-24:00 CE(S)T). Send the printout over and we pick one.")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--probe", metavar="YYYY-MM-DD", help="show what ENTSO-E returns for one day")
    ap.add_argument("--year", type=int)
    ap.add_argument("--sequence", type=int, default=None)
    ap.add_argument("--kind", default="intraday", choices=["intraday", "day-ahead"])
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    try:
        token()                                  # fail early if it is not set
        if a.probe:
            probe(datetime.strptime(a.probe, "%Y-%m-%d"))
            return
        if not a.year:
            ap.error("give --probe DATE or --year YEAR")
        start = datetime(a.year, 1, 1, tzinfo=timezone.utc)
        end = datetime(a.year + 1, 1, 1, tzinfo=timezone.utc)
        print(f"Fetching {a.kind} prices, DE-LU, {a.year}"
              + (f", sequence {a.sequence}" if a.sequence is not None else ""))
        s = fetch_prices(start, end, a.kind, a.sequence)
    except EntsoeError as e:
        sys.exit(f"\n{e}")
    if s.empty:
        sys.exit("No data came back. Run --probe on a day in that year first.")
    hours = s.resample("1h").mean().dropna()
    expected = int((end - start).total_seconds() // 3600)
    out = a.out or os.path.join(ROOT, "data", f"{a.kind}_DE_{a.year}"
                                + (f"_seq{a.sequence}" if a.sequence is not None else "") + ".csv")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    s.rename("price_eur_mwh").rename_axis("timestamp_utc").to_csv(out)
    print(f"\nWrote {out}\n  {len(s)} values, {len(hours)} of {expected} hours covered "
          f"({100 * len(hours) / expected:.1f} %), "
          f"mean {s.mean():.2f}, min {s.min():.2f}, max {s.max():.2f} EUR/MWh")


if __name__ == "__main__":
    main()
