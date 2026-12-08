# Day-ahead, then intraday

HEXOS so far plans against one price per hour: the day-ahead price. A site that
can also trade intraday gets a second chance. It sells or buys a position in the
day-ahead auction, and then, as intraday prices come in, it can trade away from
that position when the new price makes a different schedule cheaper.

This note describes the two-stage loop in `engine/market/intraday.py`, what it
assumes, and the experiment built on it.

## The question

What is intraday trading worth to the site on top of the day-ahead auction, and
does the answer depend on how battery wear is priced?

The second half is the reason for building this. Intraday corrections tend to be
small: move 50 kWh from one hour to the next because the price shifted. A flat
wear cost (every kWh cycled costs the same) charges such a shallow correction
like a slice of a deep cycle. A cycle-depth model charges it much less, because
shallow cycles age the cells less. If that difference is large enough, a flat
wear cost keeps the battery out of trades that are worth making.

That is a hypothesis. It has not been tested on real intraday prices yet; see
"Status" below.

## How the loop works

One loop over the year. The site re-plans every hour.

1. **Day-ahead.** Once a day, at 12:00, the plan for the next delivery day
   becomes the site's day-ahead position: its net grid exchange for each hour
   (buying or selling), settled at the day-ahead price.
2. **Intraday.** At every hour the site re-plans from its true state. It sees
   the intraday price for the next few hours (`--reveal`, default 3). Beyond
   that, it forecasts the gap between intraday and day-ahead price by letting
   the last visible gap fade out hour by hour; how fast it fades is estimated
   from the previous 30 days. Any grid exchange that differs from the position
   is a trade, settled at the intraday price of that hour plus a one-way
   transaction cost (`--spread`, default 1 EUR/MWh).
3. The first hour of the plan is carried out, and the loop moves on.

An example. At noon on Monday the site sells Tuesday's schedule day-ahead: among
other things, 300 kW of import at 14:00 for 40 EUR/MWh. On Tuesday at 11:00 the
intraday price for 14:00 shows up at 15 EUR/MWh. Re-planning now finds it cheaper
to charge the battery at 14:00, so the site imports 500 kW. The extra 200 kWh are
bought intraday at 15 EUR/MWh plus the transaction cost. The 300 kWh sold
day-ahead stay settled at 40.

Hours that have not been auctioned yet carry no position. They are planned at
the day-ahead price with no transaction cost, exactly like the ordinary
rolling-horizon solve. Intraday prices never leak into a day-ahead bid.

The baseline, `mode="da_only"`, has no intraday market: the site must deliver its
position hour by hour.

### Cost bookkeeping

Per hour, with `g` the grid exchange, `q` the position and `x` the intraday price
minus the day-ahead price:

| Part | Formula |
|---|---|
| Physical flows at day-ahead terms | `price_el * import - price_exp * export` |
| Deviation moved to the intraday price | `x * (g - q)` |
| Transaction cost | `spread * abs(g - q)` |

Grid fees and levies inside `price_el` and `price_exp` stay on the physical flow.
Gas and CHP start-ups are added as in every other HEXOS run.

### Battery wear between re-plans

The cycle-depth model splits the battery into depth segments. An ordinary
rolling-horizon solve re-sorts the stored energy into the cheapest segments at
the start of every window, which is harmless once a day but would hand an hourly
re-planner a fresh set of cheap segments 24 times a day. So the loop carries the
segment energies from one re-plan to the next (`battery.seg_init`).

Every schedule is scored afterwards with one yardstick, rainflow counting and
the same ageing function, whatever wear model made the decisions.

## What this is not

- **Not the order book.** The loop uses one intraday price per delivery hour, an
  index such as ID3 or an intraday-auction price. Real continuous trading sees a
  moving price for each hour and a limited volume at each price. One price with
  unlimited volume overstates what can be captured. The site is a price taker.
- **Not real-time information.** "Seeing" the intraday price three hours ahead is
  a simplification; an index is only final at gate closure. `--reveal 1` is the
  modest case, `--reveal all` an upper bound.
- **Not forecast repair.** PV and demand forecasts are perfect here, so the value
  of intraday as a way to fix a wrong forecast is not measured. Only price
  re-optimisation is.
- **Not a real bidder day-ahead.** Day-ahead prices are known for the whole
  look-ahead (to the end of the day after tomorrow), as in the rolling-horizon
  benchmark. Both cases share this, so it largely cancels in the difference, but
  absolute costs are optimistic.
- **Not only the battery.** The whole site trades: battery, CHP, heat pump and
  heating rod. The traded volume and the gain are the site's, not the battery's.
- Hourly resolution, Pyomo backend.

## Intraday prices

The experiment needs one intraday price per hour for the same year as the year
file. Pass it as a CSV: timestamp in the first column (UTC or with an offset), a
price column in EUR/MWh. Quarter-hourly data is averaged to hours. Hours without
a price are treated as "intraday equals day-ahead".

```bash
python scenarios/run_intraday_value.py --data 2025 --intraday data/intraday_DE_2025_seq1.csv
```

Without `--intraday`, a **synthetic placeholder** stands in: a mean-zero AR(1)
series for the gap between intraday and day-ahead price. It is not fitted to any
market. It exists so the loop, the bookkeeping and the tests could be built
before real prices were available. Output files get `_SYNTH` in their name and
the script prints a warning. Nothing computed from it is a finding.

## Getting intraday prices

The prices come from the ENTSO-E Transparency Platform, with a free security
token. The download is read-only: HEXOS asks for public market data and sends
nothing about the site or its schedules.

**1. Store the token, never in a file in the repo.** On Windows, once:

```powershell
setx ENTSOE_API_TOKEN "paste-your-token-here"
```

Close and reopen the terminal afterwards (`setx` only reaches new windows). For
this window only, `$env:ENTSOE_API_TOKEN = "..."` works too. On macOS/Linux:
`export ENTSOE_API_TOKEN=...` in your shell profile. For a GitHub Action, put it
in a repository secret of the same name.

**2. Look at what comes back for one day.** ENTSO-E publishes intraday
*auction* prices (energy prices, document A44, contract type A07). For DE-LU
there should be up to three series, one per intraday auction:

| Auction | Held | Delivery hours covered |
|---|---|---|
| IDA1 | 15:00 the day before | the whole next day |
| IDA2 | 22:00 the day before | the whole next day |
| IDA3 | 10:00 on the day | 12:00 to 24:00 |

Which sequence number is which is not documented clearly enough to assume, so
look first:

```bash
python scenarios/fetch_entsoe.py --probe 2025-07-01
```

It prints every series it finds, with the hours it covers and how far it sits
from the day-ahead price. A series covering only the afternoon is IDA3.
Continuous-trading prices (ID1, ID3, the order book) are EPEX SPOT data and are
not on ENTSO-E.

**3. Download a year and run the experiment:**

```bash
python scenarios/fetch_entsoe.py --year 2025 --sequence 1
python scenarios/run_intraday_value.py --data 2025 --intraday data/intraday_DE_2025_seq1.csv
```

The year is fetched in UTC, the way the year files count hours. Downloaded
price files stay out of git (`.gitignore`).

**Which visibility setting fits an auction price?** An auction price for the
whole day is known at once, hours before delivery. IDA1 is known at 15:00 the
day before, three hours after the day-ahead auction the loop models at 12:00.
So with IDA prices, `--reveal all` is the closer match, not an upper bound;
`--reveal 3` assumes the site learns the price later than it really would. Run
both and say which one a number comes from.

## Running it

```bash
# quick check, two weeks (about a minute)
python scenarios/run_intraday_value.py --data 2025 --days 14 --start-day 180

# bounds on how much intraday price is visible
python scenarios/run_intraday_value.py --data 2025 --days 14 --start-day 180 --reveal 1,3,all

# full year, real prices (hourly re-planning: 8,760 solves per intraday case)
python scenarios/run_intraday_value.py --data 2025 --intraday data/intraday_DE_2025_seq1.csv --workers 4

# animation of the loop over two days
python scenarios/animate_intraday_day.py
```

The script runs three wear models (blind, flat, cycle-depth), each without and
with intraday, and prints one row per run:

| Column | Meaning |
|---|---|
| cost | energy, gas, start-ups and trade costs; battery wear not included |
| ID gain | cost without intraday minus cost with it, same wear model |
| +wear | extra battery wear caused by the trading |
| net | ID gain minus extra wear |
| cost+wear | the figure to compare across all rows |
| traded | MWh bought or sold intraday |
| cycles, depth | equivalent full cycles and mean cycle depth of the battery |

It writes `results/intraday_value_<tag>.csv` and a `_traces.json` with the hourly
series, which the animation reads.

## Status

The model hook, the loop, the experiment script, the animation and the ENTSO-E
download are built and tested (`tests/test_intraday.py`, `tests/test_entsoe.py`).
The experiment has only been run on the synthetic placeholder, as a check that
the machinery works. There is no result yet. The next step is a year of real
intraday auction prices.

## Related work

Zhang, Ridinger and Wozabal (Applied Energy 427, 129228) trade a stand-alone
battery on the continuous intraday market with a rolling intrinsic strategy on
order-book data, and price degradation as a flat cost per MWh. HEXOS differs in
three ways: it uses one price per hour instead of the order book (cruder), it
optimises a whole site rather than a battery alone, and it can price wear by
cycle depth. The flat-versus-depth comparison is the part this experiment adds.
