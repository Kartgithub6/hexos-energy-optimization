"""ENTSO-E price parser and fetch loop, on sample responses in the shape the
platform returns. Nothing here touches the network or needs a token."""
from datetime import datetime, timezone

import pandas as pd
import pytest

from engine.data import entsoe

NS = "urn:iec62325.351:tc57wg16:451-3:publicationdocument:7:3"


def _doc(series):
    return f'<?xml version="1.0" encoding="UTF-8"?><Publication_MarketDocument xmlns="{NS}">' \
           f'<mRID>x</mRID>{"".join(series)}</Publication_MarketDocument>'


def _ts(start, end, res, points, seq=None, contract="A07"):
    seq_el = ("" if seq is None else
              f"<classificationSequence_AttributeInstanceComponent.position>{seq}"
              f"</classificationSequence_AttributeInstanceComponent.position>")
    pts = "".join(f"<Point><position>{p}</position><price.amount>{v}</price.amount></Point>"
                  for p, v in points)
    return (f"<TimeSeries><mRID>1</mRID><contract_MarketAgreement.type>{contract}"
            f"</contract_MarketAgreement.type>{seq_el}<curveType>A03</curveType>"
            f"<Period><timeInterval><start>{start}</start><end>{end}</end></timeInterval>"
            f"<resolution>{res}</resolution>{pts}</Period></TimeSeries>")


def test_parse_quarter_hours_and_carry_forward():
    xml = _doc([_ts("2025-07-01T00:00Z", "2025-07-01T01:00Z", "PT15M",
                    [(1, 10.0), (2, 20.0), (4, 40.0)], seq=1)])
    (s,) = entsoe.parse_a44(xml)
    assert s["sequence"] == 1 and s["contract"] == "A07" and s["resolution"] == "PT15M"
    assert list(s["prices"].values) == [10.0, 20.0, 20.0, 40.0]       # position 3 repeats 2
    assert s["prices"].index[0] == pd.Timestamp("2025-07-01T00:00Z")
    assert str(s["prices"].index.tz) == "UTC"


def test_parse_keeps_separate_series_apart():
    xml = _doc([_ts("2025-07-01T00:00Z", "2025-07-01T02:00Z", "PT60M", [(1, 5), (2, 6)], seq=1),
                _ts("2025-07-01T10:00Z", "2025-07-01T12:00Z", "PT60M", [(1, 7), (2, 8)], seq=3)])
    out = entsoe.parse_a44(xml)
    assert [s["sequence"] for s in out] == [1, 3]
    assert out[1]["prices"].index[0] == pd.Timestamp("2025-07-01T10:00Z")


def test_no_matching_data_is_empty_and_other_refusals_raise():
    ack = ('<Acknowledgement_MarketDocument xmlns="urn:x"><Reason><code>999</code>'
           '<text>No matching data found for Data item ENERGY_PRICES</text></Reason>'
           '</Acknowledgement_MarketDocument>')
    assert entsoe.parse_a44(ack) == []
    with pytest.raises(entsoe.EntsoeError, match="exceeds the allowed limit"):
        entsoe.parse_a44(ack.replace("No matching data found for Data item ENERGY_PRICES",
                                     "The amount of requested data exceeds the allowed limit"))


def test_missing_token_says_what_to_do(monkeypatch):
    monkeypatch.delenv(entsoe.TOKEN_ENV, raising=False)
    with pytest.raises(entsoe.EntsoeError, match=entsoe.TOKEN_ENV):
        entsoe.token()


def test_fetch_stitches_chunks_and_trims_to_the_period(monkeypatch):
    calls = []

    def fake(start, end, kind, sequence, zone):
        calls.append((start, end, kind, sequence))
        a, b = pd.Timestamp(start), pd.Timestamp(end)
        n = int((b - a) / pd.Timedelta("1h")) + 2                       # spills past the end
        return _doc([_ts(a.strftime("%Y-%m-%dT%H:%MZ"), (a + pd.Timedelta(hours=n)).strftime("%Y-%m-%dT%H:%MZ"),
                         "PT60M", [(i + 1, float(i)) for i in range(n)], seq=sequence)])

    monkeypatch.setattr(entsoe, "request_a44", fake)
    start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    end = datetime(2025, 1, 25, tzinfo=timezone.utc)
    s = entsoe.fetch_prices(start, end, "intraday", 1, chunk_days=10, pause=0, verbose=False)
    assert len(calls) == 3 and all(c[3] == 1 for c in calls)
    assert len(s) == 24 * 24 and s.index.is_unique and s.index.is_monotonic_increasing
    assert s.index[0] == pd.Timestamp(start) and s.index[-1] < pd.Timestamp(end)


def test_fetch_refuses_a_mixed_answer(monkeypatch):
    def fake(start, end, kind, sequence, zone):
        return _doc([_ts("2025-01-01T00:00Z", "2025-01-01T01:00Z", "PT60M", [(1, 1)], seq=1),
                     _ts("2025-01-01T00:00Z", "2025-01-01T01:00Z", "PT60M", [(1, 2)], seq=2)])
    monkeypatch.setattr(entsoe, "request_a44", fake)
    with pytest.raises(entsoe.EntsoeError, match="sequence"):
        entsoe.fetch_prices(datetime(2025, 1, 1, tzinfo=timezone.utc),
                            datetime(2025, 1, 2, tzinfo=timezone.utc), pause=0, verbose=False)
