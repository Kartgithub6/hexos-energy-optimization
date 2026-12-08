"""
engine.data.entsoe
==================
Prices from the ENTSO-E Transparency Platform (https://transparency.entsoe.eu).

Read-only: every call is a download of public market data. Nothing about the
site, the model or its schedules is sent anywhere.

The security token is read from the environment variable ENTSOE_API_TOKEN. It
is never written to a file, a log or the console by this module, and it must
never be committed. On GitHub it belongs in a repository secret.

What is requested
-----------------
Energy prices, documentType A44, for one bidding zone (in_Domain = out_Domain):

    contract_MarketAgreement.type = A01   day-ahead (SDAC)
    contract_MarketAgreement.type = A07   intraday

For intraday, `sequence` (sent as classificationSequence_AttributeInstanceComponent
.position) picks one series when several are published. For DE-LU these are
expected to be the three pan-European intraday auctions (IDA1, IDA2, IDA3,
live since June 2024), but the mapping is not documented clearly enough to
trust blind: run `scenarios/fetch_entsoe.py --probe` first and look.

ENTSO-E publishes auction results. Continuous-trading prices (the ID1 / ID3
indices, the order book) are EPEX SPOT data and are not expected here.

Response format
---------------
Publication_MarketDocument > TimeSeries > Period (timeInterval start/end,
resolution PT15M/PT30M/PT60M) > Point (position, price.amount). With curveType
A03, a point that repeats the previous value is left out, so values are
carried forward to the end of each period.
"""
from __future__ import annotations

import os
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

import pandas as pd

API = "https://web-api.tp.entsoe.eu/api"
TOKEN_ENV = "ENTSOE_API_TOKEN"
ZONES = {"DE-LU": "10Y1001A1001A82H"}
CONTRACT = {"day-ahead": "A01", "intraday": "A07"}
UA = {"User-Agent": "HEXOS (github.com/Kartgithub6/hexos-energy-optimization)"}
RES_MIN = {"PT15M": 15, "PT30M": 30, "PT60M": 60}


class EntsoeError(RuntimeError):
    pass


def token() -> str:
    t = os.environ.get(TOKEN_ENV, "").strip()
    if not t:
        raise EntsoeError(
            f"No ENTSO-E token. Set the environment variable {TOKEN_ENV} first "
            "(see docs/INTRADAY.md, 'Getting intraday prices').")
    return t


# ------------------------------------------------------------------ parsing
def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child(el, name):
    for c in el:
        if _local(c.tag) == name:
            return c
    return None


def _text(el, path):
    for name in path.split("/"):
        el = _child(el, name) if el is not None else None
    return el.text.strip() if el is not None and el.text else None


def _ts(s: str) -> pd.Timestamp:
    return pd.Timestamp(s.replace("Z", "+00:00")).tz_convert("UTC")


def parse_a44(xml: str | bytes) -> list[dict]:
    """All TimeSeries in an A44 response, each as
    {"sequence": int | None, "contract": str | None, "resolution": str,
     "prices": pd.Series (UTC index, EUR/MWh)}.

    An "Acknowledgement" saying no data matches returns []. Any other
    acknowledgement raises EntsoeError with the platform's reason."""
    root = ET.fromstring(xml)
    if _local(root.tag).startswith("Acknowledgement"):
        reason = " ".join(t.text.strip() for t in root.iter()
                          if _local(t.tag) == "text" and t.text)
        if "no matching data" in reason.lower():
            return []
        raise EntsoeError(f"ENTSO-E: {reason or 'request refused'}")

    out = []
    for ts in (e for e in root if _local(e.tag) == "TimeSeries"):
        seq, contract = None, None
        for c in ts:
            name = _local(c.tag)
            if name.lower().startswith("classificationsequence") and c.text:
                seq = int(c.text.strip())
            elif name == "contract_MarketAgreement.type" and c.text:
                contract = c.text.strip()
        for period in (e for e in ts if _local(e.tag) == "Period"):
            res = _text(period, "resolution")
            if res not in RES_MIN:
                raise EntsoeError(f"unexpected resolution {res!r}")
            step = timedelta(minutes=RES_MIN[res])
            start = _ts(_text(period, "timeInterval/start"))
            end = _ts(_text(period, "timeInterval/end"))
            n = int((end - start) / step)
            given = {}
            for p in (e for e in period if _local(e.tag) == "Point"):
                given[int(_text(p, "position"))] = float(_text(p, "price.amount"))
            if not given:
                continue
            vals, last = [], None
            for pos in range(1, n + 1):          # carry forward (curveType A03)
                last = given.get(pos, last)
                vals.append(last)
            s = pd.Series(vals, index=pd.date_range(start, periods=n, freq=step),
                          name="price_eur_mwh", dtype="float64").dropna()
            out.append({"sequence": seq, "contract": contract, "resolution": res, "prices": s})
    return out


# ------------------------------------------------------------------ fetching
def _fmt(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y%m%d%H%M")


def request_a44(start: datetime, end: datetime, kind="intraday", sequence=None,
                zone="DE-LU", retries=4, timeout=90) -> str:
    """One raw A44 request (span at most one year). Returns the XML text."""
    params = {"documentType": "A44", "in_Domain": ZONES[zone], "out_Domain": ZONES[zone],
              "periodStart": _fmt(start), "periodEnd": _fmt(end),
              "contract_MarketAgreement.type": CONTRACT[kind]}
    if sequence is not None:
        params["classificationSequence_AttributeInstanceComponent.position"] = str(sequence)
    query = urllib.parse.urlencode(dict(params, securityToken=token()))
    wait = 15
    for attempt in range(retries):
        try:
            req = urllib.request.Request(f"{API}?{query}", headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            if e.code == 401:
                raise EntsoeError("ENTSO-E rejected the token (HTTP 401). Check "
                                  f"{TOKEN_ENV}; a new token can take a while to activate.") from None
            if e.code == 400 and "Acknowledgement" in body:
                return body                      # parse_a44 reads the reason
            if e.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                time.sleep(wait if e.code != 429 else 60)
                wait *= 2
                continue
            raise EntsoeError(f"ENTSO-E HTTP {e.code}: {body[:300]}") from None
        except urllib.error.URLError as e:
            if attempt < retries - 1:
                time.sleep(wait)
                wait *= 2
                continue
            raise EntsoeError(f"could not reach ENTSO-E: {e.reason}") from None
    raise EntsoeError("ENTSO-E: retries exhausted")


def fetch_prices(start: datetime, end: datetime, kind="intraday", sequence=None,
                 zone="DE-LU", chunk_days=10, pause=0.5, verbose=True) -> pd.Series:
    """Prices from start to end (UTC), fetched in chunks, as one series at the
    published resolution. With several series in the answer (no `sequence`
    given), raises: pick one with `sequence`."""
    parts, t = [], start
    while t < end:
        u = min(end, t + timedelta(days=chunk_days))
        series = parse_a44(request_a44(t, u, kind, sequence, zone))
        seqs = {s["sequence"] for s in series}
        if len(seqs) > 1:
            raise EntsoeError(f"several series in the answer (sequences {sorted(seqs, key=str)}); "
                              "choose one with --sequence")
        for s in series:
            parts.append(s["prices"])
        if verbose:
            n = sum(len(s["prices"]) for s in series)
            print(f"  {t:%Y-%m-%d} .. {u:%Y-%m-%d}: {n} values")
        t = u
        time.sleep(pause)
    if not parts:
        return pd.Series(dtype="float64", name="price_eur_mwh",
                         index=pd.DatetimeIndex([], tz="UTC"))
    s = pd.concat(parts).sort_index()
    s = s[~s.index.duplicated(keep="last")]
    return s[(s.index >= pd.Timestamp(start)) & (s.index < pd.Timestamp(end))]
