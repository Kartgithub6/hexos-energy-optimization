"""
engine.market.position
======================
Position keeping, mark-to-market (MtM) valuation, and daily P&L attribution
sitting directly on top of `engine.market.bidding`.

Sign convention (matches bidding.py everywhere):
  positive = NET IMPORTER (buying electricity from the grid) [kW]
  negative = NET EXPORTER (selling electricity to the grid)  [kW]

Economic convention for MtM and P&L:
  For a site with open net position q [kW] over interval `dt_hours` [h]:
  - Energy volume V = q * dt_hours / 1000.0  [MWh]
  - A buyer (q > 0) is SHORT the market: if price rises (+delta_p), the cost
    to cover that energy goes UP -> negative MtM / negative P&L.
  - A seller (q < 0) is LONG the market: if price rises (+delta_p), the value
    of that energy goes UP -> positive MtM / positive P&L.
  Therefore:
      MtM_value = -sum(V_h * price_h)          [EUR]
      P&L_move  = -sum(V_h * (p_new - p_old))  [EUR]
"""
from __future__ import annotations

from typing import Dict, Iterable, Mapping, Optional


# ---------------------------------------------------------------------------
# 1. Build running position from dispatch decisions (and optional bid curves)
# ---------------------------------------------------------------------------
def _extract_net_kw(dispatch_schedule) -> Dict[int, float]:
    """Normalize supported dispatch formats into {hour: net_kw}."""
    # Case A: already {hour: net_kw} (e.g. bidding.clear_day or self_schedule_position)
    if isinstance(dispatch_schedule, Mapping):
        if "import" in dispatch_schedule and "export" in dispatch_schedule:
            imp = dispatch_schedule["import"]
            exp = dispatch_schedule["export"]
            hours = dispatch_schedule.get("T", list(range(len(imp))))
            return {int(h): float(imp[i]) - float(exp[i]) for i, h in enumerate(hours)}
        return {int(h): float(q) for h, q in dispatch_schedule.items()}

    # Case B: sequence of per-hour net kW values
    return {i: float(q) for i, q in enumerate(dispatch_schedule)}


def build_position(
    dispatch_schedule,
    bid_curves: Optional[Mapping[int, Mapping]] = None,
    dt_hours: float = 1.0,
) -> Dict[str, object]:
    """Turn a sequence of dispatch decisions (and bids, if any) into a running
    position: volume committed per delivery hour.

    Parameters
    ----------
    dispatch_schedule : dict or list
        Either:
          - {hour: net_kw} from `bidding.clear_day` / `self_schedule_position`
          - {"import": [...], "export": [...]} from `extract_results`
          - list of hourly net_kw values
    bid_curves : dict, optional
        Optional {hour: curve_dict} from `bidding.build_day_bid_curves` or
        `build_scenario_bid_curves`, stored alongside for auditability.
    dt_hours : float
        Duration of each delivery interval in hours (1.0 = hourly, 0.25 = 15-min).

    Returns
    -------
    dict with:
      hourly_kw       : {hour: net_kw}
      hourly_mwh      : {hour: net_mwh}
      cumulative_mwh  : {hour: running_total_mwh}
      total_mwh       : float
      dt_hours        : float
      has_bid_curves  : bool
      bid_summary     : {hour: {"min_p", "max_p", "q_at_min_p", "q_at_max_p"}}
    """
    if dt_hours <= 0:
        raise ValueError("dt_hours must be positive")

    hourly_kw = _extract_net_kw(dispatch_schedule)
    hours_sorted = sorted(hourly_kw.keys())

    hourly_mwh: Dict[int, float] = {}
    cumulative_mwh: Dict[int, float] = {}
    running = 0.0
    for h in hours_sorted:
        v = hourly_kw[h] * dt_hours / 1000.0  # kW -> MWh
        hourly_mwh[h] = v
        running += v
        cumulative_mwh[h] = running

    bid_summary: Dict[int, Dict[str, float]] = {}
    if bid_curves is not None:
        for h in hours_sorted:
            c = bid_curves.get(h)
            if c and c.get("points"):
                pts = sorted(c["points"], key=lambda x: x[0])
                bid_summary[h] = {
                    "min_p": float(pts[0][0]),
                    "max_p": float(pts[-1][0]),
                    "q_at_min_p": float(pts[0][1]),
                    "q_at_max_p": float(pts[-1][1]),
                }

    return {
        "hourly_kw": hourly_kw,
        "hourly_mwh": hourly_mwh,
        "cumulative_mwh": cumulative_mwh,
        "total_mwh": running,
        "dt_hours": float(dt_hours),
        "has_bid_curves": bid_curves is not None,
        "bid_summary": bid_summary,
    }


# ---------------------------------------------------------------------------
# 2. Mark-to-market valuation
# ---------------------------------------------------------------------------
def _to_price_map(curve, hours: Iterable[int]) -> Dict[int, float]:
    if isinstance(curve, Mapping):
        return {int(h): float(curve[h]) for h in hours}
    return {int(h): float(curve[i]) for i, h in enumerate(hours)}


def mark_to_market(
    position: Mapping[str, object],
    forward_curve,
    yesterday_value: Optional[float] = None,
) -> Dict[str, object]:
    """Value the open position against current forward/day-ahead prices [EUR/MWh].

    Returns
    -------
    dict with:
      value_eur         : total MtM value today [EUR]
      hourly_value_eur  : {hour: mtm_eur}
      delta_eur         : value_today - yesterday_value (None if not provided)
      total_mwh         : net open volume [MWh]
    """
    hourly_mwh: Dict[int, float] = position["hourly_mwh"]  # type: ignore[assignment]
    hours = sorted(hourly_mwh.keys())
    prices = _to_price_map(forward_curve, hours)

    hourly_value: Dict[int, float] = {}
    total_val = 0.0
    for h in hours:
        # Negative sign: buyer (positive MWh) owes money; seller (negative MWh) earns money
        v = -hourly_mwh[h] * prices[h]
        hourly_value[h] = v
        total_val += v

    delta = None if yesterday_value is None else (total_val - float(yesterday_value))
    return {
        "value_eur": total_val,
        "hourly_value_eur": hourly_value,
        "delta_eur": delta,
        "total_mwh": float(position["total_mwh"]),  # type: ignore[arg-type]
    }


# ---------------------------------------------------------------------------
# 3. Daily P&L attribution: existing position vs. new trades
# ---------------------------------------------------------------------------
def daily_pnl(
    position_today: Mapping[str, object],
    position_yesterday: Mapping[str, object],
    price_move,
    price_today,
) -> Dict[str, object]:
    """Decompose one day's P&L into:
      1. Existing position P&L (mark move on yesterday's open position)
      2. New-trade P&L (volume change priced at today's market price)

    Invariant:
      existing_pnl_eur + new_trade_pnl_eur == mtm_today["value_eur"] - mtm_yesterday["value_eur"]
    """
    v_today: Dict[int, float] = position_today["hourly_mwh"]  # type: ignore[assignment]
    v_yest: Dict[int, float] = position_yesterday["hourly_mwh"]  # type: ignore[assignment]
    hours = sorted(set(v_today.keys()) | set(v_yest.keys()))

    dp_map = _to_price_map(price_move, hours)
    p_today_map = _to_price_map(price_today, hours)

    existing_by_h: Dict[int, float] = {}
    new_trade_by_h: Dict[int, float] = {}
    existing_total = 0.0
    new_trade_total = 0.0

    for h in hours:
        vy = v_yest.get(h, 0.0)
        vt = v_today.get(h, 0.0)
        dq = vt - vy

        ex_pnl = -vy * dp_map[h]
        nt_pnl = -dq * p_today_map[h]

        existing_by_h[h] = ex_pnl
        new_trade_by_h[h] = nt_pnl
        existing_total += ex_pnl
        new_trade_total += nt_pnl

    return {
        "existing_pnl_eur": existing_total,
        "new_trade_pnl_eur": new_trade_total,
        "total_pnl_eur": existing_total + new_trade_total,
        "hourly_existing_pnl_eur": existing_by_h,
        "hourly_new_trade_pnl_eur": new_trade_by_h,
    }


# ---------------------------------------------------------------------------
# Quick runnable self-test (no external files required)
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    yest_dispatch = {14: 200.0, 15: 150.0, 16: -100.0, 17: -200.0}
    today_dispatch = {14: 180.0, 15: 150.0, 16: -120.0, 17: -250.0}

    p_yest = {14: 60.0, 15: 65.0, 16: 120.0, 17: 160.0}   # EUR/MWh
    p_today = {14: 62.0, 15: 65.0, 16: 135.0, 17: 175.0}  # EUR/MWh
    p_move = {h: p_today[h] - p_yest[h] for h in p_yest}

    pos_yest = build_position(yest_dispatch, dt_hours=1.0)
    pos_today = build_position(today_dispatch, dt_hours=1.0)

    mtm_yest = mark_to_market(pos_yest, p_yest)
    mtm_today = mark_to_market(pos_today, p_today, yesterday_value=mtm_yest["value_eur"])
    pnl = daily_pnl(pos_today, pos_yest, p_move, price_today=p_today)

    print(f"Yesterday net position : {pos_yest['total_mwh']:+.3f} MWh | MtM: {mtm_yest['value_eur']:+.2f} EUR")
    print(f"Today net position     : {pos_today['total_mwh']:+.3f} MWh | MtM: {mtm_today['value_eur']:+.2f} EUR")
    print(f"MtM delta              : {mtm_today['delta_eur']:+.2f} EUR")
    print(f"Daily P&L (existing)   : {pnl['existing_pnl_eur']:+.2f} EUR")
    print(f"Daily P&L (new trades) : {pnl['new_trade_pnl_eur']:+.2f} EUR")
    print(f"Daily P&L (total)      : {pnl['total_pnl_eur']:+.2f} EUR")