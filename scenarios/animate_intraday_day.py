"""
animate_intraday_day.py
=======================
A short looping animation of the two-stage loop at work: the clock moves
through the day, intraday prices arrive a few hours ahead, and the site trades
away from the position it sold day-ahead.

Three panels, one clock:
  price     day-ahead price (tomorrow's appears at the 12:00 auction), and the
            intraday price as far as it is visible
  grid      the day-ahead position and what the site actually exchanged; the
            shaded gap is traded intraday
  battery   state of charge with and without intraday trading

Reads the traces written by run_intraday_value.py and writes a GIF
(1200 x 1200 px, LinkedIn's square format).

    python scenarios/run_intraday_value.py --data 2025 --days 14 --start-day 180
    python scenarios/animate_intraday_day.py
    python scenarios/animate_intraday_day.py --text short            # less wording
    python scenarios/animate_intraday_day.py --text minimal --preview   # just the still
    python scenarios/animate_intraday_day.py --font "Bahnschrift"    # any installed font

WORDING. Every piece of text in the picture is in the TEXT table just below.
Edit a string, or add a preset of your own, and select it with --text. An empty
string means "do not draw that". Strings may use {E} (battery kWh) and {dataset}.

If the traces come from the synthetic placeholder prices, the "synth" line is
always drawn, whatever the preset says: it is a picture of the method, not of a
market. No money figures are drawn either; with made-up intraday prices they
would read like a result. `--tally` adds a running count of the energy traded.
"""
import _paths  # noqa

import argparse
import datetime as dt
import glob
import json
import os

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib import font_manager as fm
from matplotlib.animation import FuncAnimation, PillowWriter
from matplotlib.lines import Line2D

# ---------------------------------------------------------------- the wording
TEXT = {
    "full": {
        "subtitle": "A site with a {E:g} kWh battery sells a day-ahead position, "
                    "then re-plans every hour as intraday prices arrive",
        "key": "Shaded area: traded intraday, away from the day-ahead position",
        "p_price": "Price, EUR/MWh",
        "p_grid": "Grid exchange, kW  (above zero: buying)",
        "p_soc": "Battery state of charge, %",
        "seen": "intraday price seen this far",
        "auction": "tomorrow is auctioned at 12:00",
        "xlabel": "hour of day (UTC)",
        "leg_da": "day-ahead",
        "leg_id": "with intraday",
        "synth": "SYNTHETIC intraday prices: a placeholder, not market data",
        "foot": "HEXOS · Pyomo/HiGHS · {dataset} day-ahead prices",
    },
    "short": {
        "subtitle": "Sell a position day-ahead, then re-plan every hour",
        "key": "Shaded: traded intraday",
        "p_price": "Price, EUR/MWh",
        "p_grid": "Grid exchange, kW",
        "p_soc": "Battery charge, %",
        "seen": "",
        "auction": "",
        "xlabel": "",
        "leg_da": "day-ahead",
        "leg_id": "intraday",
        "synth": "Synthetic intraday prices",
        "foot": "HEXOS",
    },
    "minimal": {
        "subtitle": "",
        "key": "",
        "p_price": "Price",
        "p_grid": "Grid",
        "p_soc": "Battery",
        "seen": "",
        "auction": "",
        "xlabel": "",
        "leg_da": "day-ahead",
        "leg_id": "intraday",
        "synth": "Synthetic intraday prices",
        "foot": "",
    },
}
# ----------------------------------------------------------------------------

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
RES = os.path.join(ROOT, "results")
DA, ID = "#5B50C4", "#C2410C"                       # day-ahead, intraday (validated pair)
INK, MUTED, GRID, BG, BAND = "#1b1b3a", "#52514e", "#e6e5e0", "#fdfcf9", "#efeee8"
FONT_PREFERENCE = ["Segoe UI", "Calibri", "Inter", "Helvetica", "Arial"]
LEFT, RIGHT = 0.09, 0.97                            # one left edge for every piece of text


def newest_traces():
    files = sorted(glob.glob(os.path.join(RES, "intraday_value_*_traces.json")), key=os.path.getmtime)
    if not files:
        raise SystemExit("No traces in results/. Run scenarios/run_intraday_value.py first.")
    return files[-1]


def pick_font(wanted):
    """The font to draw with: the one asked for if it is installed, else the
    first installed one from a short list, else matplotlib's own DejaVu Sans."""
    for name in ([wanted] if wanted else FONT_PREFERENCE):
        try:
            fm.findfont(name, fallback_to_default=False)
            return name
        except ValueError:
            continue
    if wanted:
        have = sorted({f.name for f in fm.fontManager.ttflist})
        print(f"! Font '{wanted}' is not installed (or matplotlib has not seen it yet); using DejaVu Sans.")
        print("  Installed families include: " + ", ".join(have[:40]) + (" ..." if len(have) > 40 else ""))
    return "DejaVu Sans"


def step_xy(values, x0=0):
    """x and y for a step line that holds each hourly value for its hour."""
    x = [x0 + i for i in range(len(values) + 1)]
    return x, list(values) + [values[-1]]


def fit(fig, artist, right=RIGHT, floor=5.0):
    """Shrink a text until it ends before `right` (figure fraction), so a wide
    font cannot push a line off the picture."""
    r = fig.canvas.get_renderer()
    while artist.get_window_extent(r).x1 > right * fig.bbox.width and artist.get_fontsize() > floor:
        artist.set_fontsize(artist.get_fontsize() - 0.2)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--traces", default=None, help="default: the newest traces file in results/")
    ap.add_argument("--wear", default="cycle-depth", choices=["blind", "flat", "cycle-depth"])
    ap.add_argument("--day", default="auto", help="first day to show (0 = first day in the traces); "
                    "'auto' picks the stretch with the most intraday trading")
    ap.add_argument("--days", type=int, default=2)
    ap.add_argument("--fps", type=int, default=6)
    ap.add_argument("--hold", type=float, default=2.5, help="seconds to hold the last frame")
    ap.add_argument("--text", default="full", choices=list(TEXT), help="wording preset (see TEXT at the top)")
    ap.add_argument("--note", default=None,
                    help="one line under the heading, e.g. what happened on this day")
    ap.add_argument("--utc-offset", type=int, default=0,
                    help="show clock and axis in local time, e.g. 2 for German summer time")
    ap.add_argument("--tz-name", default="German time",
                    help="what to call that local time on the axis")
    ap.add_argument("--source", default=None,
                    help="replace the data line at the bottom, e.g. a proper credit "
                         "(ignored for synthetic prices: that label always stays)")
    ap.add_argument("--font", default=None,
                    help="font family to draw with, e.g. \"Segoe UI\", \"Bahnschrift\", \"Georgia\", \"Consolas\"")
    ap.add_argument("--tally", action="store_true", help="show the energy traded intraday so far")
    ap.add_argument("--preview", action="store_true", help="write only the still image (fast), to try fonts and wording")
    ap.add_argument("--out", default=None)
    a = ap.parse_args()

    off = a.utc_offset
    font = pick_font(a.font)
    plt.rcParams["font.family"] = font

    path = a.traces or newest_traces()
    with open(path) as f:
        tr = json.load(f)
    meta = tr["meta"]
    key_id = next((k for k in tr["runs"] if k.startswith(f"{a.wear}|intraday|")), None)
    if key_id is None:
        raise SystemExit(f"No intraday run for wear model '{a.wear}' in {path}")
    reveal = key_id.split("|")[2]
    run, ref = tr["runs"][key_id], tr["runs"][f"{a.wear}|da_only|-"]
    n_days = meta["hours"] // 24
    span = min(a.days, n_days)
    dev_all = [g - p for g, p in zip(run["grid"], run["position"])]
    if a.day == "auto":
        day0 = max(range(n_days - span + 1),
                   key=lambda d: sum(abs(v) for v in dev_all[d * 24:(d + span) * 24]))
    else:
        day0 = min(int(a.day), n_days - span)
    lo, n = day0 * 24, span * 24
    sl = slice(lo, lo + n)

    p_da, p_id = tr["price_da"][sl], tr["price_id"][sl]
    pos, grid, dev = run["position"][sl], run["grid"][sl], dev_all[sl]
    E = meta["E_cap"]
    soc_id = [100 * v / E for v in run["soc"][sl]]
    soc_da = [100 * v / E for v in ref["soc"][sl]]
    vis = n if reveal == "all" else int(reveal)

    txt = {k: v.format(E=E, dataset=meta["dataset"]) for k, v in TEXT[a.text].items()}
    if off and not txt["xlabel"]:
        txt["xlabel"] = f"{a.tz_name} (UTC{off:+d})"
    if meta.get("synthetic") and not txt["synth"]:  # the label cannot be wished away
        txt["synth"] = TEXT["full"]["synth"]

    try:                                            # calendar labels (year files are UTC hour-of-year)
        start = dt.datetime(int(meta["year"]), 1, 1) + dt.timedelta(days=meta["start_day"] + day0)
    except (KeyError, ValueError):
        start = None

    def clock(h):
        if start is None:
            return f"Day {day0 + h // 24 + 1} · {h % 24:02d}:00"
        return (start + dt.timedelta(hours=h + off)).strftime("%a %d %b · %H:00")

    fig = plt.figure(figsize=(6, 6), dpi=200, facecolor=BG)
    width = RIGHT - LEFT
    # header lines present -> where the panels may start; panels share what is left
    hdr_lines = [(t, c) for t, c in ((txt["subtitle"], MUTED), (txt["key"], INK),
                                     (a.note, INK)) if t]
    HDR_Y = [0.905, 0.868, 0.831]
    hdr_bottom = HDR_Y[len(hdr_lines) - 1] if hdr_lines else 0.945
    avail = (hdr_bottom - 0.088) - 0.13 - 0.12
    hp, hg, hs = (avail * f / 0.53 for f in (0.205, 0.175, 0.15))
    ax_s = fig.add_axes([LEFT, 0.13, width, hs])
    ax_g = fig.add_axes([LEFT, 0.13 + hs + 0.055, width, hg])
    ax_p = fig.add_axes([LEFT, 0.13 + hs + 0.055 + hg + 0.065, width, hp])

    head = fig.text(LEFT, 0.945, "", fontsize=15, color=INK, fontweight="bold", va="baseline")
    notes = [fig.text(LEFT, y, t, fontsize=7.4, color=c)
             for (t, c), y in zip(hdr_lines, HDR_Y)]
    fig.legend(handles=[Line2D([], [], color=DA, lw=2, label=txt["leg_da"]),
                        Line2D([], [], color=ID, lw=2, label=txt["leg_id"])],
               loc="upper right", bbox_to_anchor=(RIGHT + 0.005, 0.985), ncol=2, frameon=False,
               fontsize=7.5, labelcolor=INK, handlelength=1.6, columnspacing=1.4)
    if meta.get("synthetic"):
        notes.append(fig.text(LEFT, 0.052, txt["synth"], fontsize=6.8, color=INK, fontweight="bold"))
    else:
        notes.append(fig.text(LEFT, 0.052, a.source or f"Intraday prices: {meta['intraday_source']}",
                              fontsize=6.8, color=MUTED))
    if txt["foot"]:
        notes.append(fig.text(LEFT, 0.027, txt["foot"], fontsize=6.3, color=MUTED))
    for t in notes:
        fit(fig, t)

    pad = lambda v, f=0.08: (min(v) - f * (max(v) - min(v) or 1), max(v) + f * (max(v) - min(v) or 1))
    ylim_p = pad(p_da + p_id)
    ylim_g = pad(pos + grid)
    ticks = list(range((-off) % 6, n + 1, 6))          # every 6 h of local time
    labels = [f"{(t + off) % 24:02d}" for t in ticks]
    midnights = list(range(((-off) % 24) or 24, n, 24))  # local midnights inside the window

    def dress(ax, title, ylim, last=False):
        ax.set_facecolor(BG)
        ax.set_xlim(0, n)
        ax.set_ylim(*ylim)
        ax.set_title(title, fontsize=8, color=INK, loc="left", pad=4)
        ax.grid(axis="y", color=GRID, lw=0.6)
        ax.set_axisbelow(True)
        for s in ("top", "right", "left"):
            ax.spines[s].set_visible(False)
        ax.spines["bottom"].set_color(GRID)
        ax.tick_params(axis="both", length=0, labelsize=6.5, labelcolor=MUTED)
        ax.set_xticks(ticks, labels if last else [""] * len(ticks))
        ax.yaxis.set_major_locator(plt.MaxNLocator(4))
        for x in midnights:
            ax.axvline(x, color=GRID, lw=0.8)

    def draw(h):
        """State of the world at the start of hour h: hours before h are delivered."""
        seen = min(n, h + vis)                      # intraday price known up to here
        # the day-ahead auction runs at 12:00: from then on tomorrow's prices and position exist
        auctioned = n if h >= n else min(n, ((h // 24) + (2 if h % 24 >= 12 else 1)) * 24)
        head.set_text(clock(min(h, n - 1)) if h < n else clock(n - 1).split(" · ")[0] + " · end of day")
        for ax in (ax_p, ax_g, ax_s):
            ax.clear()

        dress(ax_p, txt["p_price"], ylim_p)
        if h < n:
            ax_p.axvspan(h, seen, color=BAND, lw=0)
        ax_p.step(*step_xy(p_da[:auctioned]), where="post", color=DA, lw=1.4)
        if seen > 0:
            ax_p.step(*step_xy(p_id[:seen]), where="post", color=ID, lw=1.8)
        if txt["seen"] and h < n and vis < n:
            ax_p.text(min(seen, n) + 0.4 if seen < n - 9 else h - 0.4, ylim_p[1],
                      txt["seen"], fontsize=6, color=MUTED, va="top",
                      ha="left" if seen < n - 9 else "right")

        dress(ax_g, txt["p_grid"], ylim_g)
        if a.tally:                                 # same row as the panel title, right-aligned
            ax_g.set_title(f"Traded intraday so far: {sum(abs(v) for v in dev[:h]) / 1000:.2f} MWh",
                           loc="right", fontsize=8, color=INK, pad=4)
        ax_g.axhline(0, color=MUTED, lw=0.6)
        ax_g.step(*step_xy(pos[:auctioned]), where="post", color=DA, lw=1.4)
        if h > 0:
            x, y = step_xy(grid[:h])
            ax_g.step(x, y, where="post", color=ID, lw=1.8)
            ax_g.fill_between(x, y, step_xy(pos[:h])[1], step="post", color=ID, alpha=0.22, lw=0)
        if txt["auction"] and auctioned < n:
            ax_g.text(auctioned + 0.4, ylim_g[1], txt["auction"], fontsize=6,
                      color=MUTED, va="top")

        dress(ax_s, txt["p_soc"], (-6, 106), last=True)
        if h > 0:
            xs = list(range(h + 1))
            ax_s.plot(xs, [soc_da[0]] + soc_da[:h], color=DA, lw=1.4)
            ax_s.plot(xs, [soc_id[0]] + soc_id[:h], color=ID, lw=1.8)
        if txt["xlabel"]:
            ax_s.set_xlabel(txt["xlabel"], fontsize=6.5, color=MUTED, labelpad=2)

        if h < n:
            for ax in (ax_p, ax_g, ax_s):
                ax.axvline(h, color=INK, lw=0.9)
        return []

    base = os.path.splitext(path)[0].replace("_traces", "") + f"_anim_{a.wear}"
    out = a.out or base + ".gif"
    still = os.path.splitext(out)[0] + "_still.png"
    if a.preview:
        draw(min(n, 30))
        fig.savefig(still)
        print(f"wrote {still}  (font: {font}, wording: {a.text})")
        return
    frames = list(range(n + 1)) + [n] * int(a.hold * a.fps)
    anim = FuncAnimation(fig, lambda i: draw(frames[i]), frames=len(frames), blit=False)
    anim.save(out, writer=PillowWriter(fps=a.fps))
    draw(min(n, 30))                                # a still for a quick look
    fig.savefig(still)
    print(f"wrote {out}\n      {still}\n"
          f"(days {day0}..{day0 + span - 1} of the traces, wear model {a.wear}, sees {reveal} h, "
          f"font {font}, wording {a.text})")


if __name__ == "__main__":
    main()
