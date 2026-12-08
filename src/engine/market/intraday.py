"""
engine.market.intraday
======================
Two-stage operation: sell or buy a position in the day-ahead auction, then
trade away from it intraday as the intraday price comes in.

What is simulated
-----------------
One loop over the year, one re-plan every `step` hours:

  1. Day-ahead. Once a day at `auction_hour`, the plan for the next delivery
     day becomes the site's day-ahead POSITION: its net grid exchange per
     hour (+ buy / - sell), settled at the day-ahead price.
  2. Intraday. At every step the site re-plans from its true state. For the
     next `reveal` hours it sees the intraday price. Further out it forecasts
     the gap between intraday and day-ahead price by letting the last visible
     gap fade out hour by hour (`persistence`). Any grid exchange that differs
     from the position is a traded DEVIATION, settled at the intraday price
     of that hour plus a one-way transaction cost (`spread`).
  3. The first `step` hours of the plan are carried out, and the loop moves on.

Hours that have not been auctioned yet have no position: they are planned at
the day-ahead price, free of any transaction cost, exactly like the ordinary
rolling-horizon solve.

mode="da_only" is the baseline: there is no intraday market, so the site must
deliver its position hour by hour (deviations are priced out of reach).

Cost bookkeeping, per hour (g = import - export, q = position, x = intraday
price - day-ahead price):

    physical flows at day-ahead terms   price_el*import - price_exp*export
    deviation settled intraday          x * (g - q)
    transaction cost                    spread * |g - q|

The first line is what the site would pay if it had bought everything
day-ahead; the second moves the deviation from the day-ahead to the intraday
price. Grid fees inside price_el/price_exp stay on the physical flow.

What this is not (stated plainly)
---------------------------------
  * It uses ONE intraday price per delivery hour (an index such as ID3 or an
    intraday-auction price), not the order book. Real continuous trading sees
    a moving price for each hour and a finite book depth; a single price with
    unlimited volume overstates what can be captured. The site is a price
    taker throughout.
  * "Seeing" the intraday price `reveal` hours ahead is a simplification: an
    index is only final at gate closure. reveal=1 is the modest case;
    reveal="all" (the whole window) is an upper bound.
  * Physical forecasts (PV, demand) are perfect here, so the value of intraday
    as a way to fix forecast errors is NOT measured, only price re-optimisation.
  * Day-ahead prices are known for the whole look-ahead window (up to the end
    of the day after tomorrow), as in the rolling-horizon benchmark. A real
    bidder forecasts them. Both modes share this, so it largely cancels in the
    difference between them, but the absolute costs are optimistic.
  * Hourly resolution. Pyomo backend only.
"""
from __future__ import annotations

import copy
import time

from engine.model.build import build_model
from engine.postprocess.extract import extract_results
from engine.solve import state as carry
from engine.solve.single import solve

BIG_SPREAD = 10.0            # EUR/kWh: "no intraday market" in da_only mode
SERIES = ["import", "export", "pv_used", "charge", "discharge", "soc",
          "chp_el", "chp_gas", "hp_el", "rod_el", "h_soc"]


def _window_end(k, n, auction_hour):
    """Look ahead to the end of tomorrow; after today's auction, to the end of
    the day after (so the day being auctioned is planned with a day in hand)."""
    d, h = divmod(k, 24)
    return min(n, (d + 2) * 24 if h < auction_hour else (d + 3) * 24)


def _persistence(x, k, days=30):
    """Lag-1 autocorrelation of the intraday-minus-day-ahead series over the
    `days` before hour k (past values only), clipped to [0, 0.95]."""
    h = x[max(0, k - days * 24):k]
    if len(h) < 48:
        return 0.0
    mean = sum(h) / len(h)
    den = sum((v - mean) ** 2 for v in h)
    if den <= 0:
        return 0.0
    num = sum((h[i] - mean) * (h[i - 1] - mean) for i in range(1, len(h)))
    return min(max(num / den, 0.0), 0.95)


def simulate(data, x_id, cfg, mode="intraday", reveal=1, step=1, spread=0.001,
             persistence="auto", auction_hour=12, verbose=False):
    """Run the two-stage loop over the whole of `data`.

    data     engine time-series dict (hourly); price_el / price_exp are the
             site's day-ahead import and export prices in EUR/kWh.
    x_id     intraday price minus day-ahead price per hour, EUR/kWh.
    mode     "intraday" or "da_only".
    reveal   hours of intraday price visible at each re-plan, or "all".
    step     hours carried out per re-plan (24 and auction_hour must divide by it).
    spread   one-way transaction cost on traded deviations, EUR/kWh.
    persistence
             how the gap between intraday and day-ahead price is forecast
             beyond the visible hours: it decays from the last visible value
             by this factor per hour. 0 means "expect the day-ahead price";
             "auto" estimates the factor from the previous 30 days (past
             values only).
    """
    if mode not in ("intraday", "da_only"):
        raise ValueError("mode must be 'intraday' or 'da_only'")
    if 24 % step or auction_hour % step:
        raise ValueError("step must divide 24 and auction_hour")
    n = len(data["T"])
    if len(x_id) != n:
        raise ValueError(f"x_id needs {n} values, got {len(x_id)}")
    live = mode == "intraday"
    x = list(x_id) if live else [0.0] * n
    s_dev = spread if live else BIG_SPREAD
    if not live:                           # nothing changes between auctions:
        step = 12 if auction_hour % 12 == 0 else step   # re-plan twice a day

    pos = [None] * n                       # day-ahead position, kW; None = not auctioned
    out = {k: [] for k in SERIES}
    out["hourly_cost"] = []                # cash per hour, start-up costs excluded
    cost = {"flows_da": 0.0, "id_settlement": 0.0, "spread": 0.0, "gas": 0.0}
    traded = 0.0
    st = carry.initial_state(cfg)
    st["batt_seg"] = None
    t0, n_solves, k = time.time(), 0, 0

    while k < n:
        end = _window_end(k, n, auction_hour)
        w = end - k
        vis = w if reveal == "all" else min(int(reveal), w)
        phi = 0.0
        if live and 0 < vis < w:
            phi = _persistence(x, k) if persistence == "auto" else float(persistence)
        xi = []
        for i in range(w):
            if pos[k + i] is None:         # not auctioned: bought day-ahead, at that price
                xi.append(0.0)
            elif i < vis:
                xi.append(x[k + i])
            else:
                xi.append(x[k + vis - 1] * phi ** (i - vis + 1) if phi > 0 else 0.0)
        wdata = {"T": list(range(w)),
                 "price_el": [data["price_el"][k + i] + xi[i] for i in range(w)],
                 "price_exp": [data["price_exp"][k + i] + xi[i] for i in range(w)],
                 "pv_avail": data["pv_avail"][k:end], "dem_el": data["dem_el"][k:end],
                 "dem_heat": data["dem_heat"][k:end], "cop": data["cop"][k:end]}
        wcfg = carry.window_cfg(copy.deepcopy(cfg), st, k, end, n)
        if st["batt_seg"] is not None:
            wcfg["battery"]["seg_init"] = list(st["batt_seg"])
            wcfg["battery"]["soc_init"] = sum(st["batt_seg"])
        wcfg["intraday"] = {
            "position": [pos[k + i] if pos[k + i] is not None else 0.0 for i in range(w)],
            "spread": [s_dev if pos[k + i] is not None else 0.0 for i in range(w)]}

        m = build_model(wdata, wcfg, 1.0, cyclic=False)
        solve(m)
        r = extract_results(m)
        n_solves += 1

        # the day-ahead auction: the plan becomes the position
        if k == 0:
            first, last = 0, min(24, n)
        elif k % 24 == auction_hour:
            first, last = (k // 24 + 1) * 24, min((k // 24 + 2) * 24, n)
        else:
            first = last = 0
        for t in range(first, last):
            pos[t] = r["import"][t - k] - r["export"][t - k]

        commit = min(step, w)
        for i in range(commit):
            t = k + i
            imp, exp = r["import"][i], r["export"][i]
            dev = imp - exp - pos[t]
            if abs(dev) < 1e-6:
                dev = 0.0
            cost["flows_da"] += data["price_el"][t] * imp - data["price_exp"][t] * exp
            cost["id_settlement"] += x[t] * dev
            cost["spread"] += (spread if live else 0.0) * abs(dev)
            cost["gas"] += cfg["price_gas"] * r["chp_gas"][i]
            traded += abs(dev)
            out["hourly_cost"].append(
                data["price_el"][t] * imp - data["price_exp"][t] * exp + x[t] * dev
                + (spread if live else 0.0) * abs(dev) + cfg["price_gas"] * r["chp_gas"][i])
            for key in SERIES:
                out[key].append(r[key][i])
        st = carry.advance(st, r, cfg, commit)
        st["batt_soc"] = r["soc"][commit - 1]
        st["hstor_soc"] = r["h_soc"][commit - 1]
        if "seg_e" in r:
            cap = cfg["battery"]["E_cap"] / len(r["seg_e"])
            st["batt_seg"] = [min(max(seg[commit - 1], 0.0), cap) for seg in r["seg_e"]]
            st["batt_soc"] = sum(st["batt_seg"])
        k += commit
        if verbose and n_solves % 500 == 0:
            print(f"  ...{mode}: hour {k}/{n}")

    out["position"] = [p if p is not None else 0.0 for p in pos]
    out["deviation"] = [out["import"][t] - out["export"][t] - out["position"][t] for t in range(n)]
    out["costs"] = dict(cost, startup=st["startup_cost"])
    out["cost"] = sum(cost.values()) + st["startup_cost"]
    out["traded_kwh"] = traded
    out["chp_starts"] = st["starts"]
    out["n_solves"] = n_solves
    out["secs"] = time.time() - t0
    return out


# --------------------------------------------------------------- price inputs
def synthetic_spread(n, sigma=12.0, phi=0.7, seed=0):
    """A PLACEHOLDER for (intraday - day-ahead) in EUR/MWh, for building and
    testing the machinery before real intraday prices are available.

    A mean-zero AR(1): x[t] = phi * x[t-1] + noise, scaled so its standard
    deviation is `sigma`. The numbers are not fitted to any market; nothing
    computed from this series is a finding about real intraday trading.
    """
    import random
    rng = random.Random(seed)
    innov = sigma * (1.0 - phi * phi) ** 0.5
    x, out = 0.0, []
    for _ in range(n):
        x = phi * x + rng.gauss(0.0, innov)
        out.append(x)
    return out


def load_intraday_csv(path, year, n, column=None):
    """Intraday prices from a CSV, aligned to a HEXOS year file.

    The CSV needs a timestamp column first (UTC, or with an offset) and a price
    column in EUR/MWh (`column`, default: the first numeric column). Quarter-
    hourly data is averaged to hours. Returns (prices, missing): a list of n
    values indexed by hour of the year in UTC, None where the file has no price,
    and the number of such hours.
    """
    import pandas as pd
    df = pd.read_csv(path, index_col=0)
    df.index = pd.to_datetime(df.index, utc=True, format="ISO8601")
    if column is None:
        column = df.select_dtypes("number").columns[0]
    s = df[column].astype("float64").dropna().resample("1h").mean().dropna()
    start = pd.Timestamp(year=year, month=1, day=1, tz="UTC")
    hoy = ((s.index - start).total_seconds() // 3600).astype(int)
    by_hour = dict(zip(hoy, s.to_numpy()))
    prices = [by_hour.get(t) for t in range(n)]
    return prices, sum(p is None for p in prices)
