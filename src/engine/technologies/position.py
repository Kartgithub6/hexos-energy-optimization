"""
engine.technologies.position
============================
A day-ahead position the site has already sold or bought, and the cost of
trading away from it intraday.

Switched on with cfg["intraday"] (off by default, so every existing config and
result is unchanged):

  position   kW per step: the net grid exchange committed day-ahead
             (+ buy / - sell), same sign convention as engine.market.bidding
  spread     EUR/kWh per step: one-way cost of trading one kWh away from the
             position (half the bid-ask spread plus fees). A step with spread
             0 has no position yet (not auctioned) and is left free.

For every step with a position the model splits the grid exchange into the
position plus a traded deviation:

    p_import - p_export == position + dev_buy - dev_sell

and adds  spread * (dev_buy + dev_sell)  to the objective. The price the
deviation settles at is not handled here: the caller shifts price_el and
price_exp of that step by (intraday price - day-ahead price), which prices
the whole grid exchange at the intraday price; the part that equals the
position is a constant and does not change the decision. See
engine.market.intraday for the bookkeeping.
"""
import pyomo.environ as pyo


def add_position(m, spec):
    pos, spr = list(spec["position"]), list(spec["spread"])
    n = len(list(m.T))
    if len(pos) != n or len(spr) != n:
        raise ValueError(f"intraday.position and intraday.spread need {n} values each")
    if any(s < 0 for s in spr):
        raise ValueError("intraday.spread must be >= 0")
    NN = pyo.NonNegativeReals
    m.dev_buy = pyo.Var(m.T, domain=NN)
    m.dev_sell = pyo.Var(m.T, domain=NN)
    idx = {t: i for i, t in enumerate(m.T)}

    def link(m, t):
        i = idx[t]
        if spr[i] <= 0:                       # no position yet: leave the step free
            m.dev_buy[t].fix(0.0)
            m.dev_sell[t].fix(0.0)
            return pyo.Constraint.Skip
        return m.p_import[t] - m.p_export[t] == pos[i] + m.dev_buy[t] - m.dev_sell[t]
    m.dev_link = pyo.Constraint(m.T, rule=link)
    m.deviation_cost_terms = lambda m: sum(
        spr[idx[t]] * (m.dev_buy[t] + m.dev_sell[t]) * m.dt for t in m.T if spr[idx[t]] > 0)
