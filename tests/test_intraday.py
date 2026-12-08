"""
test_intraday.py
================
The two-stage loop: a day-ahead position, then intraday trades away from it.

Three layers are checked:
  * the model hook (engine.technologies.position): off by default, pins the
    grid exchange when deviating is priced out, charges the transaction cost;
  * the carry of cycle-depth segment energies between re-plans (seg_init);
  * the simulator (engine.market.intraday): bookkeeping adds up, the day-ahead
    bid is made on day-ahead prices only, "no intraday" really means none, and
    the price inputs (synthetic placeholder, CSV loader) behave.
"""
import copy

import pytest

from engine import make_data, build_model, solve, extract_results
from engine.market.intraday import (simulate, synthetic_spread, load_intraday_csv,
                                    _window_end, _persistence)
from engine.technologies.wear import segment_costs, wear_cfg
from helpers import base_cfg, with_battery, run, TOL

CD = {"model": "cycle_depth", "capex_eur_per_kwh": 200.0, "cycle_life_efc": 6000,
      "dod_exponent": 1.5, "segments": 5}


def _flat(n, price=0.20, load=5.0):
    return make_data(list(range(n)), [price] * n, [0.0] * n, [0] * n, [load] * n, [0] * n,
                     cop=[3.0] * n)


def _site(wear=None):
    """Battery-only site: 10 kWh, 5 kW, 95 % each way."""
    cfg = with_battery(base_cfg(), 10.0, 5.0)
    cfg["battery"]["eta_ch"] = cfg["battery"]["eta_dis"] = 0.95
    if wear:
        cfg["battery"]["wear"] = dict(wear)
    return cfg


def _days(n_days):
    """A daily price shape with no two hours alike (keeps the optimum unique),
    buy price 1.5 ct above the sell price, flat 4 kW load, some midday PV."""
    n = n_days * 24
    shape = [0.060, 0.052, 0.047, 0.044, 0.049, 0.063, 0.085, 0.104, 0.097, 0.078, 0.061, 0.050,
             0.041, 0.038, 0.045, 0.058, 0.082, 0.111, 0.128, 0.119, 0.101, 0.088, 0.074, 0.066]
    mid = [shape[h % 24] * (1 + 0.07 * (h // 24)) + 0.0003 * (h % 7) for h in range(n)]
    pv = [6.0 if 10 <= h % 24 <= 14 else 0.0 for h in range(n)]
    return make_data(list(range(n)), [p + 0.015 for p in mid], [p - 0.015 for p in mid],
                     pv, [4.0] * n, [0] * n, cop=[3.0] * n)


# ------------------------------------------------------------- the model hook
def test_position_is_off_by_default():
    m = build_model(_flat(4), _site())
    assert not hasattr(m, "dev_buy")
    assert getattr(m, "deviation_cost_terms", None) is None


def test_hours_without_a_position_are_free():
    data = _days(1)
    cfg = _site()
    free = copy.deepcopy(cfg)
    free["intraday"] = {"position": [0.0] * 24, "spread": [0.0] * 24}
    assert run(data, free)["cost"] == pytest.approx(run(data, cfg)["cost"], abs=TOL)


def test_deviation_is_charged_per_kwh_both_ways():
    cfg = base_cfg()                                   # no flexibility: the load must be met
    n = 4
    for position, dev in ((3.0, 2.0), (8.0, 3.0)):     # short 2 kW, long 3 kW (5 kW load)
        c = copy.deepcopy(cfg)
        c["intraday"] = {"position": [position] * n, "spread": [0.01] * n}
        r = run(_flat(n), c)
        assert r["cost"] == pytest.approx(0.20 * 5.0 * n + 0.01 * dev * n, abs=TOL)
        assert sum(r["dev_buy"]) + sum(r["dev_sell"]) == pytest.approx(dev * n, abs=TOL)


def test_a_dear_deviation_pins_the_grid_exchange():
    data = _days(1)
    plan = run(data, _site())
    position = [plan["import"][t] - plan["export"][t] for t in range(24)]
    other = copy.deepcopy(data)                        # prices turned upside down
    other["price_el"] = [0.20 - p for p in data["price_el"]]
    other["price_exp"] = [p - 0.03 for p in other["price_el"]]
    cfg = _site()
    cfg["intraday"] = {"position": position, "spread": [10.0] * 24}
    r = run(other, cfg)
    for t in range(24):
        assert r["import"][t] - r["export"][t] == pytest.approx(position[t], abs=1e-5)


def test_bad_position_raises():
    cfg = _site()
    cfg["intraday"] = {"position": [0.0] * 3, "spread": [0.0] * 4}
    with pytest.raises(ValueError):
        build_model(_flat(4), cfg)
    cfg["intraday"] = {"position": [0.0] * 4, "spread": [0.0, -0.1, 0.0, 0.0]}
    with pytest.raises(ValueError):
        build_model(_flat(4), cfg)


# ------------------------------------------------- carrying the depth segments
def test_segment_energies_are_reported_and_add_up():
    r = run(_days(1), _site(CD))
    assert len(r["seg_e"]) == 5
    for t in range(24):
        assert sum(seg[t] for seg in r["seg_e"]) == pytest.approx(r["soc"][t], abs=1e-5)


def test_seg_init_decides_what_a_discharge_costs():
    """Same 2 kWh in the battery. Held in the shallowest segment it is cheap to
    use; held in the deepest it is dear. A price between the two marginal wear
    costs must discharge the first and leave the second alone."""
    costs = segment_costs(wear_cfg({"wear": CD}), 1.0)
    price = (costs[0] + costs[-1]) / 2
    data = _flat(1, price=price)
    out = {}
    for name, seg in (("shallow", [2.0, 0, 0, 0, 0]), ("deep", [0, 0, 0, 0, 2.0])):
        cfg = with_battery(base_cfg(), 10.0, 5.0)
        cfg["battery"].update(wear=dict(CD), soc_init=2.0, seg_init=seg)
        m = build_model(data, cfg, 1.0, cyclic=False)
        solve(m)
        out[name] = extract_results(m)["discharge"][0]
    assert out["shallow"] == pytest.approx(2.0, abs=1e-5)
    assert out["deep"] == pytest.approx(0.0, abs=1e-5)


def test_seg_init_of_wrong_length_raises():
    cfg = _site(CD)
    cfg["battery"]["seg_init"] = [1.0, 1.0]
    with pytest.raises(ValueError):
        build_model(_flat(2), cfg)


# -------------------------------------------------------------- the simulator
def _check_books(data, x, r, spread, live=True):
    n = len(data["T"])
    total = 0.0
    for t in range(n):
        g = r["import"][t] - r["export"][t]
        assert r["deviation"][t] == pytest.approx(g - r["position"][t], abs=1e-6)
        src = r["import"][t] + r["pv_used"][t] + r["discharge"][t]
        snk = data["dem_el"][t] + r["export"][t] + r["charge"][t]
        assert src == pytest.approx(snk, abs=1e-4), f"electricity balance broke at hour {t}"
        dev = r["deviation"][t] if abs(r["deviation"][t]) >= 1e-6 else 0.0
        total += data["price_el"][t] * r["import"][t] - data["price_exp"][t] * r["export"][t]
        if live:
            total += x[t] * dev + spread * abs(dev)
    assert r["cost"] == pytest.approx(total, abs=1e-6)
    assert sum(r["hourly_cost"]) == pytest.approx(total, abs=1e-6)
    assert r["traded_kwh"] == pytest.approx(sum(abs(d) for d in r["deviation"]), abs=1e-3)


def test_books_add_up():
    data = _days(3)
    x = [v / 1000 for v in synthetic_spread(72, 15.0, 0.7, 3)]
    r = simulate(data, x, _site(), mode="intraday", reveal=3, spread=0.001)
    assert all(len(r[k]) == 72 for k in ("import", "soc", "position", "deviation"))
    assert r["traded_kwh"] > 0
    _check_books(data, x, r, 0.001)


def test_da_only_delivers_the_position_and_ignores_intraday_prices():
    data = _days(3)
    x = [v / 1000 for v in synthetic_spread(72, 15.0, 0.7, 3)]
    a = simulate(data, x, _site(), mode="da_only")
    b = simulate(data, [0.0] * 72, _site(), mode="da_only")
    assert a["traded_kwh"] == pytest.approx(0.0, abs=1e-3)
    assert a["cost"] == pytest.approx(b["cost"], abs=1e-6)
    assert a["costs"]["id_settlement"] == 0.0 and a["costs"]["spread"] == 0.0
    _check_books(data, x, a, 0.0, live=False)


def test_hourly_replanning_alone_changes_nothing():
    """Intraday mode with no price gap and a transaction cost nobody would pay
    is the day-ahead-only case, re-planned every hour instead of twice a day."""
    data = _days(3)
    ref = simulate(data, [0.0] * 72, _site(), mode="da_only")
    r = simulate(data, [0.0] * 72, _site(), mode="intraday", reveal=1, spread=5.0)
    assert r["n_solves"] == 72 and ref["n_solves"] == 6
    assert r["traded_kwh"] == pytest.approx(0.0, abs=1e-3)
    assert r["cost"] == pytest.approx(ref["cost"], abs=1e-4)


def test_day_ahead_bid_is_made_on_day_ahead_prices():
    """Intraday prices for a day that has not been auctioned yet must not leak
    into its day-ahead bid, even when the whole window is 'visible'."""
    data = _days(3)
    x = [0.0] * 24 + [0.04 if h % 2 else -0.04 for h in range(48)]   # day 1 quiet, then wild
    a = simulate(data, x, _site(), mode="intraday", reveal="all", spread=0.001)
    b = simulate(data, x, _site(), mode="da_only")
    for t in range(48):                                # day 1 (bid at hour 0), day 2 (bid at hour 12)
        assert a["position"][t] == pytest.approx(b["position"][t], abs=1e-4), f"hour {t}"


def test_seeing_the_intraday_price_pays():
    """Flat day-ahead price, so the day-ahead plan has nothing to arbitrage.
    An intraday price that swings every other hour is worth trading on."""
    n = 72
    data = make_data(list(range(n)), [0.10] * n, [0.10] * n, [0] * n, [4.0] * n, [0] * n,
                     cop=[3.0] * n)
    x = [0.03 if (h // 2) % 2 else -0.03 for h in range(n)]
    ref = simulate(data, x, _site(), mode="da_only")
    r = simulate(data, x, _site(), mode="intraday", reveal="all", spread=0.001)
    assert r["cost"] < ref["cost"] - 0.5
    assert r["traded_kwh"] > 10
    _check_books(data, x, r, 0.001)


def test_cycle_depth_segments_are_carried_between_replans():
    data = _days(2)
    x = [v / 1000 for v in synthetic_spread(48, 15.0, 0.7, 5)]
    r = simulate(data, x, _site(CD), mode="intraday", reveal=3, spread=0.001)
    assert len(r["soc"]) == 48 and min(r["soc"]) >= -1e-6 and max(r["soc"]) <= 10.0 + 1e-6
    _check_books(data, x, r, 0.001)


def test_bad_arguments_raise():
    data = _days(1)
    with pytest.raises(ValueError):
        simulate(data, [0.0] * 24, _site(), mode="spot")
    with pytest.raises(ValueError):
        simulate(data, [0.0] * 23, _site())
    with pytest.raises(ValueError):
        simulate(data, [0.0] * 24, _site(), step=5)


# ---------------------------------------------------------------- small parts
def test_window_reaches_one_more_day_after_the_auction():
    assert _window_end(0, 240, 12) == 48
    assert _window_end(11, 240, 12) == 48
    assert _window_end(12, 240, 12) == 72
    assert _window_end(47, 240, 12) == 96
    assert _window_end(230, 240, 12) == 240


def test_persistence_uses_past_values_only():
    x = synthetic_spread(2000, 10.0, 0.8, 1)
    assert _persistence(x, 10) == 0.0                       # too little history
    assert _persistence(x, 1500) == pytest.approx(0.8, abs=0.08)
    y = list(x)
    y[1500:] = [999.0] * 500                                # the future must not matter
    assert _persistence(y, 1500) == _persistence(x, 1500)
    assert _persistence([3.0] * 200, 150) == 0.0            # constant series


def test_synthetic_spread_is_reproducible_and_shaped_as_asked():
    a = synthetic_spread(20000, 12.0, 0.7, 4)
    assert a == synthetic_spread(20000, 12.0, 0.7, 4)
    assert a != synthetic_spread(20000, 12.0, 0.7, 5)
    mean = sum(a) / len(a)
    var = sum((v - mean) ** 2 for v in a) / len(a)
    rho = sum((a[i] - mean) * (a[i - 1] - mean) for i in range(1, len(a))) / (var * len(a))
    assert abs(mean) < 1.0
    assert var ** 0.5 == pytest.approx(12.0, rel=0.08)
    assert rho == pytest.approx(0.7, abs=0.03)


def test_intraday_csv_is_aligned_by_utc_hour_of_year(tmp_path):
    p = tmp_path / "id.csv"
    p.write_text("timestamp,price\n"
                 "2025-01-01T00:00:00Z,10\n2025-01-01T00:15:00Z,20\n"
                 "2025-01-01T00:30:00Z,30\n2025-01-01T00:45:00Z,40\n"
                 "2025-01-01T03:00:00+01:00,50\n"            # 02:00 UTC
                 "2025-01-02T00:00:00Z,70\n")
    prices, missing = load_intraday_csv(str(p), 2025, 48)
    assert prices[0] == pytest.approx(25.0)                   # quarter-hours averaged
    assert prices[1] is None
    assert prices[2] == pytest.approx(50.0)
    assert prices[24] == pytest.approx(70.0)
    assert missing == 45
