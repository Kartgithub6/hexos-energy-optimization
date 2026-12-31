import pytest

from engine.market.position import build_position, mark_to_market, daily_pnl


def test_build_position_converts_kw_to_mwh_and_accumulates():
    dispatch = {14: 200.0, 15: -100.0}
    pos = build_position(dispatch, dt_hours=1.0)
    assert pos["hourly_mwh"][14] == pytest.approx(0.2)
    assert pos["hourly_mwh"][15] == pytest.approx(-0.1)
    assert pos["cumulative_mwh"][15] == pytest.approx(0.1)
    assert pos["total_mwh"] == pytest.approx(0.1)


def test_mark_to_market_sign_convention():
    # Net buyer (+kW) in cheap hour, net seller (-kW) in expensive hour -> positive MtM
    pos = build_position({14: 200.0, 16: -100.0}, dt_hours=1.0)
    mtm = mark_to_market(pos, {14: 50.0, 16: 150.0})
    assert mtm["value_eur"] == pytest.approx(-0.2 * 50.0 + 0.1 * 150.0)


def test_daily_pnl_reconciles_with_mtm_delta():
    yest_dispatch = {14: 200.0, 15: 150.0, 16: -100.0, 17: -200.0}
    today_dispatch = {14: 180.0, 15: 150.0, 16: -120.0, 17: -250.0}

    p_yest = {14: 60.0, 15: 65.0, 16: 120.0, 17: 160.0}
    p_today = {14: 62.0, 15: 65.0, 16: 135.0, 17: 175.0}
    p_move = {h: p_today[h] - p_yest[h] for h in p_yest}

    pos_yest = build_position(yest_dispatch, dt_hours=1.0)
    pos_today = build_position(today_dispatch, dt_hours=1.0)

    mtm_yest = mark_to_market(pos_yest, p_yest)
    mtm_today = mark_to_market(pos_today, p_today, yesterday_value=mtm_yest["value_eur"])
    pnl = daily_pnl(pos_today, pos_yest, p_move, price_today=p_today)

    assert pnl["total_pnl_eur"] == pytest.approx(mtm_today["delta_eur"])
    assert pnl["existing_pnl_eur"] + pnl["new_trade_pnl_eur"] == pytest.approx(mtm_today["delta_eur"])