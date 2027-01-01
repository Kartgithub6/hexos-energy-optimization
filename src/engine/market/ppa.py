"""
engine.market.ppa
=================
Fixed-price PPA hedge overlay sitting on top of `engine.market.position`.

Sign convention (matches bidding.py and position.py):
  volume_mw > 0  -> buying power under the PPA (e.g., industrial off-taker)
  volume_mw < 0  -> selling power under the PPA (e.g., solar/wind generator)
"""
from __future__ import annotations

from typing import Dict, Iterable, Mapping, Optional

from engine.market.position import mark_to_market, _to_price_map


def compare_ppa_hedge(
    spot_position: Mapping[str, object],
    realised_prices,
    strike_price: float,
    volume_mw: float,
    hours: Optional[Iterable[int]] = None,
) -> Dict[str, object]:
    """Overlay a fixed-price PPA on top of a spot position and compare
    unhedged vs. hedged MtM value.

    PPA leg cashflow:
      - Buyer  (volume_mw > 0): +V * (spot - strike)
      - Seller (volume_mw < 0):  V * (spot - strike) = -|V| * (spot - strike)
    """
    hourly_mwh: Dict[int, float] = spot_position["hourly_mwh"]  # type: ignore[assignment]
    hrs = sorted(hours if hours is not None else hourly_mwh.keys())
    dt = float(spot_position["dt_hours"])  # type: ignore[arg-type]
    p_spot = _to_price_map(realised_prices, hrs)

    unhedged_mtm = mark_to_market(spot_position, p_spot)["value_eur"]
    ppa_leg_eur = sum((volume_mw * dt) * (p_spot[h] - strike_price) for h in hrs)

    return {
        "unhedged_eur": unhedged_mtm,
        "ppa_leg_eur": ppa_leg_eur,
        "hedged_eur": unhedged_mtm + ppa_leg_eur,
        "hedge_benefit_eur": ppa_leg_eur,
    }