import pytest

from engine.market.position import build_position
from engine.market.ppa import compare_ppa_hedge


def test_ppa_buyer_benefits_when_spot_exceeds_strike():
    # Buyer locks 4 MW at 70 EUR/MWh while spot clears at 100 EUR/MWh -> +120 EUR benefit
    pos = build_position({14: 4000.0}, dt_hours=1.0)
    res = compare_ppa_hedge(pos, {14: 100.0}, strike_price=70.0, volume_mw=4.0)

    assert res["ppa_leg_eur"] == pytest.approx(120.0)
    assert res["hedge_benefit_eur"] == pytest.approx(120.0)
    assert res["hedged_eur"] == pytest.approx(res["unhedged_eur"] + 120.0)


def test_ppa_seller_loses_upside_when_spot_exceeds_strike():
    # Seller locks -4 MW at 70 EUR/MWh while spot clears at 100 EUR/MWh -> -120 EUR vs spot
    pos = build_position({14: -4000.0}, dt_hours=1.0)
    res = compare_ppa_hedge(pos, {14: 100.0}, strike_price=70.0, volume_mw=-4.0)

    assert res["ppa_leg_eur"] == pytest.approx(-120.0)
    assert res["hedge_benefit_eur"] == pytest.approx(-120.0)
    assert res["hedged_eur"] == pytest.approx(res["unhedged_eur"] - 120.0)