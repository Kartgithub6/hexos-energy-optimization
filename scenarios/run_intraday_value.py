"""
run_intraday_value.py
=====================
What is intraday trading worth to the site on top of the day-ahead auction,
and does the answer depend on how battery wear is priced?

Same site, same year. Each wear model is run twice through the two-stage loop
in engine.market.intraday:

  day-ahead only     the site delivers its day-ahead position, hour by hour
  day-ahead + intraday
                     it may trade away from that position at the intraday
                     price, paying a one-way transaction cost

for three ways of pricing battery wear in the decision:

  blind        wear ignored
  flat         every kWh cycled costs the same (throughput model)
  cycle-depth  shallow cycles are cheap, deep ones dear

Every schedule is then scored by ONE yardstick (rainflow counting, the same
ageing function), so the cases can be compared:

  intraday gain = cost(day-ahead only) - cost(day-ahead + intraday)
  net gain      = intraday gain - extra battery wear caused by the trading

The question behind the comparison: intraday corrections tend to be shallow.
A flat wear cost charges a shallow correction like a deep cycle, so it may
keep the battery out of trades that are worth making.

INTRADAY PRICES
  --intraday FILE   a CSV of real intraday prices (timestamp first, EUR/MWh;
                    quarter-hours are averaged). Hours without a price are
                    treated as "intraday = day-ahead".
  (no file)         a SYNTHETIC placeholder series is used so the machinery can
                    be built and tested. Outputs are then marked SYNTH and are
                    not findings about a real market.

See engine/market/intraday.py for what the loop does and does not model (one
price per hour, no order book, price taker, perfect PV and demand forecasts).

Run:
    python scenarios/run_intraday_value.py --data 2025 --days 14 --start-day 180   # quick check
    python scenarios/run_intraday_value.py --data 2025 --intraday data/intraday_DE_2025_seq1.csv
    python scenarios/run_intraday_value.py --data 2025 --reveal 1,3,all            # bounds
"""
import _paths  # noqa

import argparse
import copy
import csv
import json
import os
import sys
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool

from engine import load_timeseries
from engine.data.io import make_data
from engine.market.intraday import load_intraday_csv, simulate, synthetic_spread
from engine.postprocess.wear import evaluate_wear
from engine.solve.single import solver_ready
import demo_plant

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DATA_DIR = os.path.join(ROOT, "data")
WEAR = {"blind": None, "flat": "throughput", "cycle-depth": "cycle_depth"}


def resolve_dataset(arg):
    for c in (arg, os.path.join(DATA_DIR, arg), os.path.join(DATA_DIR, f"{arg}.csv"),
              os.path.join(DATA_DIR, f"year_DE_{arg}.csv"), os.path.join(DATA_DIR, f"year_{arg}.csv")):
        if os.path.isfile(c):
            return c, os.path.splitext(os.path.basename(c))[0].replace("year_", "")
    sys.exit(f"No dataset matching '{arg}' in data/")


def window_of(data, start, hours):
    idx = range(start, min(start + hours, len(data["T"])))
    return make_data(list(range(len(idx))), *[[data[k][i] for i in idx] for k in
                     ("price_el", "price_exp", "pv_avail", "dem_el", "dem_heat", "cop")])


def _run(job):
    label, data, x, cfg, kw = job
    r = simulate(data, x, cfg, **kw)
    r["label"] = label
    return r


def run_jobs(jobs, workers):
    """Run the cases, in parallel when asked. If a worker process dies (seen on
    Windows as BrokenProcessPool), finish the rest one by one in this process."""
    if workers <= 1:
        return {r["label"]: r for r in map(_run, jobs)}
    done = {}
    try:
        with ProcessPoolExecutor(max_workers=workers) as ex:
            for r in ex.map(_run, jobs):
                done[r["label"]] = r
    except BrokenProcessPool:
        left = [j for j in jobs if j[0] not in done]
        print(f"  ! a worker process stopped; running the remaining {len(left)} case(s) here")
        for j in left:
            r = _run(j)
            done[r["label"]] = r
    return done


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="2025")
    ap.add_argument("--intraday", default=None, help="CSV of real intraday prices, EUR/MWh")
    ap.add_argument("--column", default=None, help="price column in --intraday (default: first numeric)")
    ap.add_argument("--sigma", type=float, default=12.0, help="synthetic only: std of intraday minus day-ahead, EUR/MWh")
    ap.add_argument("--phi", type=float, default=0.7, help="synthetic only: hour-to-hour persistence")
    ap.add_argument("--seed", type=int, default=0, help="synthetic only")
    ap.add_argument("--spread", type=float, default=1.0,
                    help="one-way cost of an intraday trade, EUR/MWh (half bid-ask spread plus fees)")
    ap.add_argument("--reveal", default="3",
                    help="hours of intraday price visible at each re-plan; comma list, 'all' = upper bound")
    ap.add_argument("--step", type=int, default=1, help="hours carried out per re-plan")
    ap.add_argument("--persistence", default="auto",
                    help="forecast of the intraday gap beyond the visible hours: 'auto' or a factor 0..1")
    ap.add_argument("--days", type=int, default=None)
    ap.add_argument("--start-day", type=int, default=0)
    ap.add_argument("--capex", type=float, default=200.0, help="cell replacement value, EUR/kWh")
    ap.add_argument("--cycle-life", type=float, default=6000.0)
    ap.add_argument("--dod-exponent", type=float, default=1.5)
    ap.add_argument("--segments", type=int, default=5)
    ap.add_argument("--workers", type=int, default=2)
    a = ap.parse_args()

    ok, msg = solver_ready()             # fail here, not inside a worker process
    if not ok:
        sys.exit(msg)

    path, tag = resolve_dataset(a.data)
    data = load_timeseries(path)
    n_year = len(data["T"])
    mid = [(data["price_el"][t] + data["price_exp"][t]) / 2 * 1000 for t in range(n_year)]   # EUR/MWh

    if a.intraday:
        year = int("".join(ch for ch in tag if ch.isdigit())[:4])
        prices, missing = load_intraday_csv(a.intraday, year, n_year, a.column)
        x_mwh = [(p - mid[t]) if p is not None else 0.0 for t, p in enumerate(prices)]
        source = f"{os.path.basename(a.intraday)} ({n_year - missing} of {n_year} h, rest = day-ahead)"
        synth = False
    else:
        x_mwh = synthetic_spread(n_year, a.sigma, a.phi, a.seed)
        source = f"SYNTHETIC placeholder (sigma {a.sigma:g} EUR/MWh, phi {a.phi:g}, seed {a.seed})"
        synth = True

    start = a.start_day * 24
    if a.days:
        data = window_of(data, start, a.days * 24)
    n = len(data["T"])
    x = [v / 1000.0 for v in x_mwh[start:start + n]]
    mid = mid[start:start + n]
    reveals = [r if r == "all" else int(r) for r in a.reveal.split(",")]
    pers = a.persistence if a.persistence == "auto" else float(a.persistence)

    base = demo_plant.demo_plant_cfg()
    E = base["battery"]["E_cap"]
    yard = {"capex_eur_per_kwh": a.capex, "cycle_life_efc": a.cycle_life, "dod_exponent": a.dod_exponent}

    def cfg_for(model):
        c = copy.deepcopy(base)
        if model:
            c["battery"]["wear"] = dict(yard, model=model, segments=a.segments)
        return c

    jobs = []
    for name, model in WEAR.items():
        jobs.append((f"{name}|da_only|-", data, x, cfg_for(model), {"mode": "da_only"}))
        for rv in reveals:
            jobs.append((f"{name}|intraday|{rv}", data, x, cfg_for(model),
                         {"mode": "intraday", "reveal": rv, "step": a.step,
                          "spread": a.spread / 1000.0, "persistence": pers}))

    print(f"Intraday value on {os.path.basename(path)}, {n} h from day {a.start_day}; battery {E:g} kWh")
    print(f"  intraday prices : {source}")
    print(f"  trade cost {a.spread:g} EUR/MWh one-way, re-plan every {a.step} h, visible {a.reveal} h, "
          f"persistence {a.persistence}")
    print(f"  wear yardstick  : {a.cycle_life:g} cycles, depth exponent {a.dod_exponent:g}, "
          f"cells {a.capex:g} EUR/kWh (illustrative)")
    if synth:
        print("\n  *** SYNTHETIC INTRADAY PRICES: this run checks the machinery. Its numbers are")
        print("  *** not findings about a real market. Use --intraday FILE for real prices.")
    print(f"\n  {len(jobs)} runs, hourly re-planning: a full year takes a while. Use --days for a quick check.\n")

    res = run_jobs(jobs, a.workers)

    rows = []
    for name in WEAR:
        ref = res[f"{name}|da_only|-"]
        w0 = evaluate_wear(ref["soc"], ref["charge"], ref["discharge"], E, yard, soc0=0.0)
        for rv in ["-"] + reveals:
            mode = "da_only" if rv == "-" else "intraday"
            r = res[f"{name}|{mode}|{rv}"]
            w = evaluate_wear(r["soc"], r["charge"], r["discharge"], E, yard, soc0=0.0)
            gain = ref["cost"] - r["cost"]
            extra_wear = w["cycle_wear_eur"] - w0["cycle_wear_eur"]
            rows.append({
                "dataset": tag, "hours": n, "intraday_source": source, "wear_model": name,
                "mode": mode, "reveal_h": rv, "cost_eur": r["cost"],
                "intraday_gain_eur": gain, "extra_wear_eur": extra_wear, "net_gain_eur": gain - extra_wear,
                "traded_mwh": r["traded_kwh"] / 1000.0, "id_settlement_eur": r["costs"]["id_settlement"],
                "trade_cost_eur": r["costs"]["spread"], "efc": w["efc"], "mean_cycle_depth": w["mean_depth"],
                "cycle_wear_eur": w["cycle_wear_eur"], "total_incl_wear_eur": r["cost"] + w["cycle_wear_eur"],
                "chp_starts": r["chp_starts"], "solve_s": r["secs"],
            })

    print(f"{'wear model':12s} {'mode':9s} {'sees':>4} {'cost':>9} {'ID gain':>8} {'+wear':>6} {'net':>7} "
          f"{'cost+wear':>10} {'traded':>7} {'cycles':>7} {'depth':>6}")
    for q in rows:
        da = q["mode"] == "da_only"
        gains = (f"{'':>8} {'':>6} {'':>7}" if da else
                 f"{q['intraday_gain_eur']:>8,.0f} {q['extra_wear_eur']:>6,.0f} {q['net_gain_eur']:>7,.0f}")
        print(f"{q['wear_model']:12s} {q['mode']:9s} {str(q['reveal_h']):>4} {q['cost_eur']:>9,.0f} {gains} "
              f"{q['total_incl_wear_eur']:>10,.0f} {q['traded_mwh']:>7.1f} {q['efc']:>7.1f} "
              f"{q['mean_cycle_depth']:>6.2f}")
    print("\n  cost      energy, gas, start-ups and trade costs over the period, EUR (battery wear not included)"
          "\n  ID gain   cost without intraday - cost with it, same wear model"
          "\n  +wear     extra battery wear caused by the trading; one rainflow yardstick for every row"
          "\n  net       ID gain - extra wear"
          "\n  cost+wear the figure to compare across all rows"
          "\n  traded    MWh bought or sold intraday by the whole site (battery, CHP, heat pump, rod)"
          "\n  sees      hours of intraday price visible at each re-plan")
    if synth:
        print("\n  *** SYNTHETIC intraday prices: do not quote these numbers.")

    name = f"intraday_value_{tag}" + (f"_d{a.days}s{a.start_day}" if a.days else "") + ("_SYNTH" if synth else "")
    out = os.path.join(ROOT, "results", f"{name}.csv")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", newline="") as f:
        wr = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        wr.writeheader()
        for q in rows:
            wr.writerow({k: (f"{v:.4f}" if isinstance(v, float) else v) for k, v in q.items()})

    # traces for the animation and for plots
    rd = lambda v, nd=1: [round(float(u), nd) for u in v]
    traces = {"meta": {"dataset": tag, "hours": n, "start_day": a.start_day, "intraday_source": source,
                       "synthetic": synth, "E_cap": E, "spread_eur_mwh": a.spread, "reveal": a.reveal,
                       "year": "".join(ch for ch in tag if ch.isdigit())[:4]},
              "price_da": rd(mid, 2), "price_id": rd([mid[t] + x[t] * 1000 for t in range(n)], 2), "runs": {}}
    for label, r in res.items():
        traces["runs"][label] = {"soc": rd(r["soc"]), "position": rd(r["position"]),
                                 "grid": rd([r["import"][t] - r["export"][t] for t in range(n)]),
                                 "charge": rd(r["charge"]), "discharge": rd(r["discharge"]),
                                 "hourly_cost": rd(r["hourly_cost"], 4)}
    with open(os.path.join(ROOT, "results", f"{name}_traces.json"), "w") as f:
        json.dump(traces, f)
    print(f"\nWrote {out}\n      {os.path.splitext(out)[0]}_traces.json")


if __name__ == "__main__":
    main()
