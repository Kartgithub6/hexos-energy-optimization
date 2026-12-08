"""
rank_days.py
============
Which day should the animation show? Let the prices decide, not a guess.

Ranks every day in a price file by how interesting it is for a two-stage
dispatch model, and prints the top few with the numbers behind the ranking.

    python scenarios/rank_days.py --intraday data/idaep_DE_20260601_20261125_hourly.csv
    python scenarios/rank_days.py --intraday <id.csv> --dayahead <da.csv> --by gap
    python scenarios/rank_days.py --intraday <id.csv> --dayahead <da.csv> --day 2026-09-01

Rankings:
  gap       largest single-hour gap between intraday and day-ahead
            (this is the one that matters: no gap, nothing to trade)
  spread    mean absolute gap across the day
  range     highest minus lowest intraday price in the day
  peak      highest intraday price in the day
  negative  most hours below zero

Both files need a timestamp column and a price column. The columns are found by
reading them, so the exact header does not matter, and ; or , both work.
"""
import argparse
import csv
import datetime as dt
import os
import statistics
import sys

TS_FORMATS = ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S",
              "%Y-%m-%d %H:%M", "%d.%m.%Y %H:%M", "%Y-%m-%d")


def _ts(s):
    s = (s or "").strip()
    if not s:
        return None
    if s.endswith("+00:00"):
        s = s[:-6]
    for f in TS_FORMATS:
        try:
            return dt.datetime.strptime(s, f)
        except ValueError:
            continue
    return None


def _num(s):
    s = (s or "").strip()
    if not s:
        return None
    if "," in s and "." in s:            # 1.234,50
        s = s.replace(".", "").replace(",", ".")
    elif "," in s:                       # 90,30
        s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def load(path):
    """Hourly {datetime: price}. Picks the timestamp and price columns by
    looking at the data, then averages anything finer than an hour."""
    if not os.path.exists(path):
        raise SystemExit(f"No such file: {path}")
    with open(path, newline="", encoding="utf-8-sig") as f:
        sample = f.read(4096)
        f.seek(0)
        delim = ";" if sample.count(";") > sample.count(",") else ","
        rows = [r for r in csv.reader(f, delimiter=delim) if r]
    if len(rows) < 2:
        raise SystemExit(f"{path} has no data rows")

    body = rows[1:] if _ts(rows[0][0]) is None else rows      # skip a header if present
    probe = body[: min(50, len(body))]
    width = min(len(r) for r in probe)
    i_ts = next((i for i in range(width) if all(_ts(r[i]) for r in probe)), None)
    if i_ts is None:
        raise SystemExit(f"No timestamp column found in {path}")
    i_p = next((i for i in range(width)
                if i != i_ts and sum(_num(r[i]) is not None for r in probe) > len(probe) * 0.8), None)
    if i_p is None:
        raise SystemExit(f"No price column found in {path}")

    buckets = {}
    for r in body:
        if len(r) <= max(i_ts, i_p):
            continue
        t, v = _ts(r[i_ts]), _num(r[i_p])
        if t is None or v is None:
            continue
        buckets.setdefault(t.replace(minute=0, second=0, microsecond=0), []).append(v)
    return {k: sum(v) / len(v) for k, v in buckets.items()}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--intraday", required=True)
    ap.add_argument("--dayahead", default=None)
    ap.add_argument("--by", default="gap",
                    choices=["gap", "spread", "range", "peak", "negative"])
    ap.add_argument("--top", type=int, default=12)
    ap.add_argument("--min-hours", type=int, default=20, help="skip days with gaps in the data")
    ap.add_argument("--day", default=None, help="print one day hour by hour instead of a ranking")
    a = ap.parse_args()

    idp = load(a.intraday)
    dap = load(a.dayahead) if a.dayahead else {}
    if a.dayahead:
        both = set(idp) & set(dap)
        print(f"{len(idp)} intraday hours, {len(dap)} day-ahead hours, {len(both)} overlapping")
        if not both:
            raise SystemExit("The two files do not overlap. Check the periods.")
    else:
        print(f"{len(idp)} intraday hours. No day-ahead file, so 'gap' and 'spread' are unavailable.")
        if a.by in ("gap", "spread"):
            a.by = "range"
            print("  ranking by range instead.")

    days = {}
    for t, v in idp.items():
        days.setdefault(t.date(), []).append((t, v))

    rows = []
    for d, vals in days.items():
        vals.sort()
        p = [v for _, v in vals]
        if len(p) < a.min_hours:
            continue
        gaps = [idp[t] - dap[t] for t, _ in vals if t in dap] if dap else []
        rows.append({
            "day": d,
            "hours": len(p),
            "id_mean": statistics.fmean(p),
            "id_min": min(p),
            "id_max": max(p),
            "range": max(p) - min(p),
            "peak": max(p),
            "negative": sum(1 for v in p if v < 0),
            "gap": max((abs(g) for g in gaps), default=0.0),
            "spread": statistics.fmean([abs(g) for g in gaps]) if gaps else 0.0,
            "da_mean": statistics.fmean([dap[t] for t, _ in vals if t in dap]) if gaps else None,
        })
    if not rows:
        raise SystemExit("No day had enough hours. Lower --min-hours.")

    if a.day:
        want = dt.datetime.strptime(a.day, "%Y-%m-%d").date()
        vals = sorted(days.get(want, []))
        if not vals:
            raise SystemExit(f"No data for {want}")
        print(f"\n{want}  (UTC)")
        print("  hour   intraday   day-ahead        gap")
        for t, v in vals:
            d_ = dap.get(t)
            print(f"  {t:%H:%M} {v:10.2f} "
                  + (f"{d_:11.2f} {v - d_:10.2f}" if d_ is not None else "          -          -"))
        return

    rows.sort(key=lambda r: r[a.by], reverse=True)
    head = f"\nTop {min(a.top, len(rows))} days by {a.by}   ({len(rows)} days considered)\n"
    print(head + "  day          hrs   ID mean    ID min    ID max     range   max gap  neg")
    for r in rows[: a.top]:
        print(f"  {r['day']}  {r['hours']:3d} {r['id_mean']:9.1f} {r['id_min']:9.1f} "
              f"{r['id_max']:9.1f} {r['range']:9.1f} {r['gap']:9.1f} {r['negative']:4d}")
    best = rows[0]
    print(f"\nPick: {best['day']}  (ID {best['id_min']:.0f} to {best['id_max']:.0f} EUR/MWh"
          + (f", biggest hourly gap to day-ahead {best['gap']:.0f}" if dap else "") + ")")
    print(f"Look at it hour by hour with:  --day {best['day']}")


if __name__ == "__main__":
    main()
