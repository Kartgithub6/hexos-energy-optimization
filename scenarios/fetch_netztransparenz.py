"""
fetch_netztransparenz.py
========================
Real German intraday prices, free, from the four transmission system operators.

The series is the ID-AEP (Index Ausgleichsenergiepreis), which the TSOs publish
as the "IP Index". For each quarter-hour it is the volume-weighted average price
of the last continuous intraday trades in the German market area. If less than
500 MW traded in the quarter-hour product, the hourly product's last trades are
added; below 500 MW in total the index is undefined and the row is skipped.

So it is a real traded price, not an auction price and not the whole order book.
Describe it as "the TSOs' intraday price index (ID-AEP)", never as "the intraday
price".

The same API carries reBAP, the imbalance price, which is what you pay if you
deliver something other than what you sold. Useful for checking stories about
days when imbalance went to four figures.

Set up once
-----------
1. Register at https://extranet.netztransparenz.de and ask for the WebAPI role.
2. In the Extranet, open the OAuth Manager and create a client. You get a
   Client ID and a Client Secret. You can have up to five clients.
3. Store them as environment variables, never in the repo:

       setx NETZTRANSPARENZ_CLIENT_ID     "your-client-id"
       setx NETZTRANSPARENZ_CLIENT_SECRET "your-client-secret"

   Open a new terminal afterwards.

Use
---
    python scenarios/fetch_netztransparenz.py --day 2026-09-01
    python scenarios/fetch_netztransparenz.py --start 2026-06-01 --end 2026-11-25
    python scenarios/fetch_netztransparenz.py --day 2026-09-01 --rebap

--day prints a summary of that one day and writes nothing unless you pass --out.
Any range longer than a day is written to data/intraday_DE_<start>_<end>.csv.

The written CSV has two columns, timestamp (ISO-8601, UTC) and price_eur_mwh,
at 15-minute resolution. Pass --hourly to average each hour instead.

Docs: https://www.netztransparenz.de/en/Web-API
"""
import argparse
import base64
import csv
import datetime as dt
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# Antivirus HTTPS scanning, a company VPN or a corporate proxy re-signs every
# connection with its own root certificate. Windows trusts that root, Python
# does not, and you get "self-signed certificate in certificate chain".
# truststore makes Python read the Windows certificate store, which fixes it.
#     pip install truststore
try:
    import truststore

    truststore.inject_into_ssl()
    _TRUSTSTORE = True
except Exception:
    _TRUSTSTORE = False

CTX = None  # set in main() from --cafile, otherwise the default context
TOKEN_URL = "https://identity.netztransparenz.de/users/connect/token"
BASE = "https://ds.netztransparenz.de/api/v1/data"
ENDPOINTS = {
    "idaep": "IdAep",                               # intraday price index, 15 min, EUR/MWh
    "rebap": "NrvSaldo/reBAP/Qualitaetsgesichert",  # imbalance price, 15 min, EUR/MWh
    "spot": "Spotmarktpreise",                      # spot prices; the docs say ct/kWh
}
PRICE_HINT = {"idaep": "aep", "rebap": "rebap", "spot": "preis"}
PAUSE = 0.6          # the API allows 2 requests per second per IP; stay well under
CHUNK_DAYS = 31      # the docs give no maximum range, so ask month by month


# ----------------------------------------------------------------- transport
TLS_HELP = """
Something between you and the internet is re-signing HTTPS connections: usually
antivirus with HTTPS scanning switched on, a company VPN, or a corporate proxy.
Windows trusts its root certificate, Python does not. Three ways out:

  1. pip install truststore
     Python then reads the Windows certificate store. Try this first.
  2. Turn off HTTPS/SSL scanning in your antivirus, or disconnect the VPN.
  3. Export the intercepting root certificate from Windows (certmgr.msc,
     Trusted Root Certification Authorities) as Base-64 .cer, and run with
     --cafile C:\\path\\to\\that.cer

Do not work around this by turning verification off. You are sending a client
secret over this connection.
"""


def _open(req):
    try:
        return urllib.request.urlopen(req, timeout=90, context=CTX)
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:400]
        raise SystemExit(f"HTTP {e.code} from {req.full_url}\n{body}")
    except urllib.error.URLError as e:
        if isinstance(e.reason, ssl.SSLCertVerificationError):
            raise SystemExit(
                f"Certificate check failed for {req.full_url}\n  {e.reason}\n"
                + TLS_HELP
                + ("\n(truststore is installed and in use, so the root is not in the\n"
                   " Windows store either. Try option 2 or 3.)\n" if _TRUSTSTORE else "")
            )
        raise SystemExit(f"Could not reach {req.full_url}: {e.reason}")


DISCOVERY_URL = "https://identity.netztransparenz.de/users/.well-known/openid-configuration"


def _clean_env(name):
    """setx keeps whatever you paste, quotes and trailing spaces included."""
    raw = os.environ.get(name) or ""
    val = raw.strip().strip('"').strip("'").strip()
    return val, raw != val


def _discovery():
    try:
        req = urllib.request.Request(DISCOVERY_URL)
        return json.loads(urllib.request.urlopen(req, timeout=30, context=CTX).read())
    except Exception as e:                                   # diagnostics only
        return {"_error": str(e)}


def _try_token(body, headers):
    data = urllib.parse.urlencode(body).encode()
    hdr = {"Content-Type": "application/x-www-form-urlencoded"}
    hdr.update(headers)
    req = urllib.request.Request(TOKEN_URL, data=data, headers=hdr)
    try:
        return True, json.loads(urllib.request.urlopen(req, timeout=60, context=CTX).read())["access_token"]
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code} {e.read().decode('utf-8', 'replace')[:200]}"
    except urllib.error.URLError as e:
        if isinstance(e.reason, ssl.SSLCertVerificationError):
            raise SystemExit(f"Certificate check failed for {TOKEN_URL}\n  {e.reason}\n" + TLS_HELP)
        return False, str(e.reason)


def get_token(scope=None):
    cid, cid_odd = _clean_env("NETZTRANSPARENZ_CLIENT_ID")
    sec, sec_odd = _clean_env("NETZTRANSPARENZ_CLIENT_SECRET")
    if not cid or not sec:
        raise SystemExit(
            "No credentials. Set NETZTRANSPARENZ_CLIENT_ID and "
            "NETZTRANSPARENZ_CLIENT_SECRET, then open a new terminal.\n"
            "Register at https://extranet.netztransparenz.de (OAuth Manager)."
        )
    if cid_odd or sec_odd:
        print("  note: stripped quotes or spaces from the stored credentials")

    basic = base64.b64encode(f"{cid}:{sec}".encode()).decode()
    base = {"grant_type": "client_credentials"}
    scoped = dict(base, scope=scope) if scope else None
    attempts = [
        ("client_secret_basic", dict(base), {"Authorization": f"Basic {basic}"}),
        ("client_secret_post", dict(base, client_id=cid, client_secret=sec), {}),
    ]
    if scoped:
        attempts += [
            (f"client_secret_basic + scope={scope}", dict(scoped), {"Authorization": f"Basic {basic}"}),
            (f"client_secret_post + scope={scope}", dict(scoped, client_id=cid, client_secret=sec), {}),
        ]

    errors = []
    for label, body, headers in attempts:
        ok, result = _try_token(body, headers)
        if ok:
            print(f"  authenticated ({label})")
            return result
        errors.append(f"    {label}: {result}")

    # Nothing worked. Say what the server supports and what we actually sent.
    d = _discovery()
    lines = [f"Could not get a token from {TOKEN_URL}.", "", "  tried:"] + errors + [""]
    if "_error" in d:
        lines.append(f"  (could not read the discovery document: {d['_error']})")
    else:
        for k in ("token_endpoint", "grant_types_supported",
                  "token_endpoint_auth_methods_supported", "scopes_supported"):
            if k in d:
                lines.append(f"  {k}: {d[k]}")
    lines += [
        "",
        f"  client id:     {len(cid)} characters, starts {cid[:4]!r}, ends {cid[-4:]!r}",
        f"  client secret: {len(sec)} characters",
        "",
        "'invalid_client' means the server did not accept this id and secret pair.",
        "Things to check, in order:",
        "  1. In the Extranet OAuth Manager, is the client active, and does your",
        "     account have the WebAPI reader role? A new client is sometimes not",
        "     usable straight away.",
        "  2. Are the two values the right way round, and complete? A secret is",
        "     shown once at creation; if you did not copy all of it, create a new",
        "     client and copy both values again.",
        "  3. Re-set them, then open a NEW terminal (setx only affects new ones):",
        '       setx NETZTRANSPARENZ_CLIENT_ID "..."',
        '       setx NETZTRANSPARENZ_CLIENT_SECRET "..."',
        "  4. If the secret contains % or &, store it without surrounding quotes",
        "     or create a new client until you get one without them.",
        "  5. If 'scopes_supported' above lists a scope, pass it:  --scope <name>",
    ]
    raise SystemExit("\n".join(lines))


def fetch_raw(endpoint, start, end, token):
    """The documentation disagrees with the FAQ about where the dates go, so try
    both: query parameters first, then the path form."""
    f, t = start.strftime("%Y-%m-%dT%H:%M:%S"), end.strftime("%Y-%m-%dT%H:%M:%S")
    tries = [
        f"{BASE}/{endpoint}?" + urllib.parse.urlencode({"dateFrom": f, "dateTo": t}),
        f"{BASE}/{endpoint}/{f}/{t}",
    ]
    last = None
    for url in tries:
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
        try:
            raw = urllib.request.urlopen(req, timeout=90, context=CTX).read()
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code} on {url}\n{e.read().decode('utf-8', 'replace')[:300]}"
            continue
        except urllib.error.URLError as e:
            raise SystemExit(f"Could not reach {url}: {e.reason}")
        for enc in ("utf-8-sig", "utf-8", "cp1252"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        else:
            text = raw.decode("utf-8", "replace")
        if text.strip():
            return text
        last = f"empty body from {url}"
    raise SystemExit(f"Both URL forms failed.\n{last}")


# -------------------------------------------------------------------- parsing
def _num(s):
    s = (s or "").strip().replace(".", "").replace(",", ".")
    if not s or s in {"-", "n.v.", "n/a"}:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def parse(text, price_hint="aep"):
    """Rows of (UTC datetime, price). Columns are found by name, because the
    TSOs have changed the header before."""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return []
    rdr = csv.reader(lines, delimiter=";")
    head = [h.strip().lower() for h in next(rdr)]

    def find(*needles, skip=()):
        for i, h in enumerate(head):
            if i not in skip and all(n in h for n in needles):
                return i
        return None

    def first(*candidates):
        for c in candidates:
            if c is not None:
                return c
        return None

    i_date = find("datum")
    # "Datum von" also contains "von", so look for the clock column on its own
    i_from = first(find("uhrzeit", "von"), find("von", skip=(i_date,)))
    i_price = first(find(price_hint), find("€/mwh"), find("eur/mwh"),
                    find("ct/kwh"), find("preis"), find("unterdeckt"))
    if i_date is None or i_from is None or i_price is None:
        raise SystemExit(
            "Unexpected columns: " + ";".join(head)
            + "\nRun the same command with --head and send me the first few lines.")
    # the TSOs quote some series in cent per kWh
    scale = 10.0 if "ct/kwh" in head[i_price] else 1.0
    if scale != 1.0:
        print(f"  converting {head[i_price]!r} from ct/kWh to EUR/MWh")

    out = []
    for row in rdr:
        if len(row) <= max(i_date, i_from, i_price):
            continue
        d, h, v = row[i_date].strip(), row[i_from].strip(), _num(row[i_price])
        if v is None:                        # undefined quarter-hour, under 500 MW
            continue
        for fmt in ("%Y-%m-%d %H:%M", "%d.%m.%Y %H:%M"):
            try:
                out.append((dt.datetime.strptime(f"{d} {h[:5]}", fmt), v * scale))
                break
            except ValueError:
                continue
    return out


def to_hourly(rows):
    buckets = {}
    for ts, v in rows:
        buckets.setdefault(ts.replace(minute=0, second=0), []).append(v)
    return [(k, sum(v) / len(v)) for k, v in sorted(buckets.items())]


# ----------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", help="one day, YYYY-MM-DD: print a summary of it")
    ap.add_argument("--start")
    ap.add_argument("--end", help="exclusive")
    ap.add_argument("--series", choices=["idaep", "rebap", "spot"], default=None,
                    help="idaep = intraday price index (default), rebap = imbalance price, "
                         "spot = the TSOs' spot market prices")
    ap.add_argument("--rebap", action="store_true", help="same as --series rebap")
    ap.add_argument("--head", action="store_true",
                    help="print the first lines of the raw response and stop")
    ap.add_argument("--hourly", action="store_true", help="average each hour")
    ap.add_argument("--scope", default=None,
                    help="OAuth scope, only if the token endpoint asks for one")
    ap.add_argument("--cafile", default=None,
                    help="extra root certificate (.cer/.pem) if your antivirus or VPN "
                         "re-signs HTTPS; see the note printed on a certificate error")
    ap.add_argument("--out", default=None)
    a = ap.parse_args()

    global CTX
    if a.cafile:
        CTX = ssl.create_default_context(cafile=a.cafile)
    print(f"TLS: {'system certificate store (truststore)' if _TRUSTSTORE else 'Python default roots'}"
          + (f" + {a.cafile}" if a.cafile else ""))

    if a.day:
        start = dt.datetime.strptime(a.day, "%Y-%m-%d")
        end = start + dt.timedelta(days=1)
    elif a.start and a.end:
        start = dt.datetime.strptime(a.start, "%Y-%m-%d")
        end = dt.datetime.strptime(a.end, "%Y-%m-%d")
    else:
        raise SystemExit("Give --day, or --start and --end.")

    name = a.series or ("rebap" if a.rebap else "idaep")
    hint = PRICE_HINT[name]
    token = get_token(a.scope)

    if a.head:
        text = fetch_raw(ENDPOINTS[name], start, end, token)
        print(f"\n--- first lines of {ENDPOINTS[name]} ---")
        for ln in text.splitlines()[:5]:
            print(ln)
        return

    # Some endpoints (Spotmarktpreise is one) ignore dateFrom/dateTo and hand
    # back their entire history. Trim to the window that was actually asked for,
    # and key by timestamp so repeated history does not pile up.
    found, cur = {}, start
    while cur < end:
        stop = min(cur + dt.timedelta(days=CHUNK_DAYS), end)
        print(f"  {cur:%Y-%m-%d} to {stop:%Y-%m-%d} ...", end=" ", flush=True)
        chunk = parse(fetch_raw(ENDPOINTS[name], cur, stop, token), hint)
        in_chunk = sum(1 for t, _ in chunk if cur <= t < stop)
        found.update({t: v for t, v in chunk if start <= t < end})
        print(f"{len(chunk)} returned, {len(found)} kept so far")
        if chunk and in_chunk < len(chunk) * 0.5:
            print("  this endpoint ignores the date filter and returns everything it has;"
                  "\n  trimmed to your window, no further requests needed")
            break
        cur = stop
        if cur < end:
            time.sleep(PAUSE)

    if not found:
        raise SystemExit("No values came back. Check the dates and the client's permissions.")
    rows = sorted(found.items())
    expected = int((end - start).total_seconds() // 3600)
    if rows[-1][0] < end - dt.timedelta(hours=2):
        print(f"\n  note: this series stops at {rows[-1][0]:%Y-%m-%d %H:%M} UTC, "
              f"earlier than the {end:%Y-%m-%d} you asked for.")
    if rows[0][0] > start + dt.timedelta(hours=2):
        print(f"  note: this series starts at {rows[0][0]:%Y-%m-%d %H:%M} UTC, "
              f"later than the {start:%Y-%m-%d} you asked for.")
    if a.hourly:
        rows = to_hourly(rows)

    lo = min(rows, key=lambda r: r[1])
    hi = max(rows, key=lambda r: r[1])
    label = {"idaep": "ID-AEP (intraday index)", "rebap": "reBAP (imbalance)",
             "spot": "Spot market price"}[name]
    print(f"\n{label}, {len(rows)} values, {rows[0][0]:%Y-%m-%d %H:%M} to {rows[-1][0]:%Y-%m-%d %H:%M} UTC")
    print(f"  lowest  {lo[1]:10.2f} EUR/MWh at {lo[0]:%Y-%m-%d %H:%M}")
    print(f"  highest {hi[1]:10.2f} EUR/MWh at {hi[0]:%Y-%m-%d %H:%M}")
    print(f"  mean    {sum(v for _, v in rows) / len(rows):10.2f} EUR/MWh")

    if a.day and not a.out:
        print("\n  hour   min       max      (quarter-hours, EUR/MWh)")
        for h in sorted({r[0].replace(minute=0) for r in rows}):
            q = [v for ts, v in rows if ts.replace(minute=0) == h]
            print(f"  {h:%H:%M} {min(q):9.2f} {max(q):9.2f}")
        return

    out = a.out or os.path.join(
        "data", f"{name}_DE_{start:%Y%m%d}_{end:%Y%m%d}{'_hourly' if a.hourly else ''}.csv")
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["timestamp", "price_eur_mwh"])
        for ts, v in rows:
            w.writerow([ts.strftime("%Y-%m-%dT%H:%M:%SZ"), f"{v:.4f}"])
    print(f"\nwrote {out}")
    print("Source: Netztransparenz (50Hertz, Amprion, TenneT, TransnetBW). "
          "Check their terms before you republish the numbers.")


if __name__ == "__main__":
    main()
