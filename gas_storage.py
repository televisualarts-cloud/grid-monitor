"""Gas storage: UK storage and LNG stock, per-site flows and estimated fill, and
European storage from GIE AGSI+.

Build 261129.4  (version = YYMMDD.N in UT; bump on every change to this file)
Copyright (c) 2026 Andy Smith, G7IZU. Same MIT licence as grid_server.py.

Standard library only.

Sources:
  * National Gas Data Portal API (no key), POST /publications/gasday with ids
    from National Gas's "API Data Item List" (v2.3.1):
      - per storage site, daily (D+1, ~12:30 UK): "NTS Energy Offtaken, <site>,
        Storage" (gas injected) and "System Entry Energy, <site>, D+1" (withdrawn);
      - "Storage, Daily Aggregated Stock level, D+1" (all operating sites, kWh,
        at the start of the gas day; Rough is not in it while its storage is paused);
      - LNG: "Daily Aggregated Stock level / Inflows / Outflows, D+1" (all
        terminals together; inflow = gas unloaded from tankers);
      - "Deliverability, <site>" (declared maximum withdrawal, kWh/d);
      - "Demand Actual, NTS, D+1 (Energy)" (kWh/d): GB's "average daily use" for days
        of storage, averaged over THIS CALENDAR MONTH across everything held rather
        than over the year, because gas demand is strongly seasonal
        (NTS demand includes exports to Ireland and the continent).
  * GIE AGSI+ (agsi.gie.eu): EU total and countries, daily, published about
    19:30 and 23:00 Brussels time. Needs a free key, saved as "GIE" in
    powercut_keys.json alongside the electricity operator keys.

Per-site fill is ESTIMATED: National Gas publishes the GB total stock but not each
site's. Each site's stock moves by its own daily in/out flows, it can never go
below empty or above its working capacity, and the sites must add up to the
published total. Over a year of flows those limits pin each site to a range.
Capacities: GIE's working gas volume where the site reports to GIE, otherwise
Ofgem's GB gas storage table (correct as at 20 January 2025). mcm -> GWh at
10.97 kWh/m3, the same calorific value gas_probe.py uses.

Rough: Centrica paused storage there in 2025. While National Gas shows no
storage injection or withdrawal at Rough for a year it is treated as paused:
left out of capacity, the estimate and "storage" (its live flow is production).

Public entry points:
  get_gas_storage(demand_mcm_d=None) -> dict   (cheap: last built payload)
  gie_key_status() -> dict
  save_gie_key(key) -> dict                     (tests the key with GIE first)
"""

import json
import math
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta, date
from pathlib import Path

HERE = Path(__file__).resolve().parent
STORE_FILE = HERE / "gas_storage_store.json"
KEYS_FILE = HERE / "powercut_keys.json"       # shared with powercuts.py
UA = {"User-Agent": "uk-grid-monitor/1.0 (gas storage)"}
NG_URL = "https://api.nationalgas.com/operationaldata/v1/publications/gasday"
GIE_URL = "https://agsi.gie.eu/api"

GWH_PER_MCM = 10.97           # kWh per m3, as gas_probe.KWH_PER_M3
NG_BACKFILL_DAYS = 730        # National Gas history fetched on first run
NG_KEEP_DAYS = 800
EST_WINDOW_DAYS = 365         # flows used for the per-site fill estimate
NG_IDS_PER_CALL = 4           # larger requests are refused by the API
NG_SPACING_S = 6.0            # between National Gas requests (shared IP with the server's own gas feed)
NG_BACKFILL_SPACING_S = 15.0  # gentler still for the one-off first-run history fetch
NG_BLOCK_S = 600              # back off this long after a 429
NG_SLOTS_UK = ((12, 45), (16, 15))   # after the D+1 publications
GIE_SPACING_S = 1.2
GIE_SLOTS_BRU = ((19, 40), (23, 10))  # after GIE's 19:30 and 23:00 updates
GIE_EU_FROM = "2020-10-01"    # enough for a 5-year band over the last 12 months
GIE_COUNTRY_FROM = "2020-10-01"   # the same span per country: six winters for the forecast's analogues
GIE_COUNTRY_DAYS = 400            # ...fetched in chunks this size, newest first, resuming after a stop
GIE_BACKFILL_S = 90               # time budget for one backfill pass
GIE_BACKFILL_EVERY_S = 120        # ...and the gap between passes, so it finishes in minutes, not days
LOOP_S = 300
STALE_GIE_DAYS = 5            # GIE site figure unchanged this long while National Gas shows flow -> stale

# (key, name, injected id, withdrawn id, deliverability id, Ofgem WGV mcm or None,
#  GIE (company, facility) or None, live instantaneous-flow site names)
SITES = [
    ("stublach", "Stublach", "PUBOBJ11554", "PUBOBJ11541", "PUBOBJ2458", 400,
     ("48XSTORENGYUK01P", "21W000000000101H"), ("STUBLACH",)),
    ("hornsea", "Hornsea", "PUBOBJ1007", "PUBOBJ620", "PUBOBJ2450", 308, None, ("HORNSEA",)),
    ("aldbrough", "Aldbrough", "PUBOBJ1004", "PUBOBJ614", "PUBOBJ2455", 282, None, ("ALDBROUGH",)),
    ("humbly", "Humbly Grove", "PUBOBJ1008", "PUBOBJ621", "PUBOBJ2449", 254,
     ("55XHUMBLYGROVE1H", "55WHUMBLY1GROVER"), ("HUMBLY GROVE",)),
    ("holford", "Holford", "PUBOBJ2001", "PUBOBJ2011", "PUBOBJ2456", 242,
     ("21X0000000013716", "21W000000000112C"), ("HOLFORD",)),
    ("hatfield", "Hatfield Moor", "PUBOBJ1005", "PUBOBJ616", "PUBOBJ2453", 70, None, ("HATFIELD MOOR",)),
    ("hilltop", "Hill Top", "PUBOBJ2040", "PUBOBJ2049", "PUBOBJ2457", 59, None, ("HILLTOP",)),
    ("holehouse", "Hole House Farm", "PUBOBJ1006", "PUBOBJ619", "PUBOBJ2454", None, None, ("HOLE HOUSE FARM",)),
    ("rough", "Rough", "PUBOBJ1009", "PUBOBJ624", "PUBOBJ2452", 1500, None, ("EASINGTON ROUGH ST",)),
]
STOCK_ID = "PUBOBJ330"
DEMAND_ID = "PUBOBJ1030"      # Demand Actual, NTS, D+1 (Energy), kWh per gas day
MONTH_MIN_DAYS = 20           # days of the same calendar month needed before using it
_MONTH_NAMES = ("January", "February", "March", "April", "May", "June", "July",
                "August", "September", "October", "November", "December")
LNG_STOCK, LNG_IN, LNG_OUT = "PUBOBJ336", "PUBOBJ337", "PUBOBJ338"
# Per-terminal tank inflow ("Inflow, <terminal>, LNG Importation"). Published 15:56 daily in kWh.
# These are NET like the aggregate pair: on a day a terminal's tanks gain, the gain is reported
# as inflow with outflow 0, and vice versa, so a cargo day's figure is the cargo less that day's
# send-out. Checked over 135 days (1 Jul - 12 Nov 2026): the per-terminal and aggregate sets agree
# exactly, (sum terminal in - sum terminal out) == (aggregate in - aggregate out) to 0.1 GWh every
# day, and stock[D] - stock[D-1] == in[D] - out[D]. Rows carry the same D+1 dating as the
# aggregate, so the gas day reported is the row's date minus one.
LNG_TERMINALS = [("grain", "Isle of Grain", "PUBOBJ2403", "PUBOBJ2415"),
                 ("shook", "South Hook", "PUBOBJ2411", "PUBOBJ2423"),
                 ("dragon", "Dragon", "PUBOBJ2412", "PUBOBJ2424")]
CARGO_IDS = [t[2] for t in LNG_TERMINALS] + [t[3] for t in LNG_TERMINALS]
CARGO_FETCH_DAYS = 71         # the window shown, the window before it for the trend, and a lead-in
CARGO_WINDOW_DAYS = 31        # gas days shown on the arrivals strip
CARGO_JOIN_GWH = 20.0         # consecutive days above this are one unloading episode
CARGO_KEEP_GWH = 100.0        # an episode totalling less than this is tank accounting, not a ship
CARGO_TYPICAL_GWH = 1000.0    # a cargo, roughly; used only to flag an episode as probably several
FLOW_IDS = [s[2] for s in SITES] + [s[3] for s in SITES] + [STOCK_ID, LNG_STOCK, LNG_IN, LNG_OUT, DEMAND_ID]
_demand_tried = 0.0
DELIV_IDS = [s[4] for s in SITES]

COUNTRIES = [("DE", "Germany"), ("IT", "Italy"), ("NL", "Netherlands"), ("FR", "France"),
             ("AT", "Austria"), ("ES", "Spain"), ("PL", "Poland"), ("HU", "Hungary"),
             ("CZ", "Czechia"), ("SK", "Slovakia"), ("DK", "Denmark"), ("BE", "Belgium")]
GIE_FIELDS = ("gasInStorage", "full", "injection", "withdrawal", "workingGasVolume",
              "consumption", "status")

# ---------------------------------------------------------------- seasonal shape (Eurostat)
# Days of cover divided a country's stock by its ANNUAL average use, and gas demand is nowhere
# near flat: across complete years 2019 on, January runs 1.28x the yearly mean in Spain and 1.92x
# in France, July as low as 0.45x. Every winter figure on this page therefore flattered the
# country holding it, by roughly 6-28 % in November and 22-48 % in January — the same fault GB's
# own figure had (261129.1), and for the same reason.
#
# Eurostat's monthly gas balance (nrg_cb_gasm, inland consumption, keyless, about one month
# behind) gives each country a month-by-month profile. Only the SHAPE is taken from it — each
# month's mean over the annual mean — and applied to GIE's own annual consumption, which stays
# the level. Taking a ratio makes the two sources' definitions cancel: they agree on the annual
# level to within about 10 % for most countries but differ by ~30 % for Denmark and ~11 % for the
# Netherlands (transit and exports), and none of that disagreement reaches the figure this way.
# Replacing the level outright would have moved Denmark's days by a third for reasons that have
# nothing to do with gas.
#
# Shapes are built from COMPLETE calendar years only: a part year weights whichever months it
# happens to contain, so the running year is left out until it finishes.
ES_URL = ("https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/nrg_cb_gasm"
          "?format=JSON&lang=EN&nrg_bal=IC_CAL_MG&unit=MIO_M3")
ES_SINCE_YEARS = 7            # calendar years of history requested
ES_MIN_YEARS = 2              # complete years needed before a country's shape is used
ES_TTL = 7 * 86400            # a monthly series; a weekly check is plenty
ES_EU_CODE = "EU27_2020"      # Eurostat's code for the aggregate GIE reports as "eu"
ES_ALIAS = {"GR": "EL", "GB": "UK"}      # GIE code -> Eurostat code where they differ


def _es_fetch():
    """{code: [12 shapes]} from Eurostat, built from complete calendar years only, plus the span
    it rests on. Raises on a network or format failure; the caller keeps the last good one."""
    codes = sorted({ES_ALIAS.get(c, c) for c, _ in COUNTRIES} | {ES_EU_CODE})
    since = datetime.now(timezone.utc).year - ES_SINCE_YEARS
    url = ES_URL + f"&sinceTimePeriod={since}-01" + "".join("&geo=" + c for c in codes)
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=90) as r:
        d = json.loads(r.read())
    dim, val = d.get("dimension") or {}, d.get("value") or {}
    gi = ((dim.get("geo") or {}).get("category") or {}).get("index") or {}
    ti = ((dim.get("time") or {}).get("category") or {}).get("index") or {}
    if not gi or not ti:
        raise RuntimeError("Eurostat: no geo/time dimension")
    nt = len(ti)
    inv_g = {v: k for k, v in gi.items()}
    inv_t = {v: k for k, v in ti.items()}
    series = {}
    for k, v in val.items():
        k = int(k)
        series.setdefault(inv_g.get(k // nt), {})[inv_t.get(k % nt)] = v
    shape, years, allfull = {}, {}, set()
    for code, months in series.items():
        if not code:
            continue
        by_year = {}
        for per, v in months.items():
            if not per or v is None:
                continue
            by_year.setdefault(per[:4], {})[per[5:7]] = v
        full = [y for y, m in by_year.items() if len(m) == 12]
        if len(full) < ES_MIN_YEARS:
            continue
        mm = []
        for i in range(1, 13):
            key = f"{i:02d}"
            mm.append(sum(by_year[y][key] for y in full) / len(full))
        tot = sum(mm) / 12
        if tot <= 0:
            continue
        shape[code] = [round(x / tot, 4) for x in mm]
        years[code] = len(full)
        allfull.update(full)
    if not shape:
        raise RuntimeError("Eurostat: no country had enough complete years")
    # the span reported is the COMPLETE years the shapes actually rest on, not every period the
    # API returned — the running year is in the response but contributes nothing
    yrs = sorted(allfull)
    return {"shape": shape, "years": years, "from": yrs[0] if yrs else None,
            "to": yrs[-1] if yrs else None}


def _es_shape(code, month):
    """The seasonal multiplier for a GIE country code in a month ("01".."12"), or None when
    Eurostat has no usable profile for it — in which case the caller stays on the annual basis
    rather than inventing one."""
    es = (_store or {}).get("es") or {}
    sh = (es.get("shape") or {}).get(ES_ALIAS.get(code, code))
    if not sh or len(sh) != 12:
        return None
    try:
        return sh[int(month) - 1] or None
    except (ValueError, TypeError, IndexError):
        return None


def _es_monthly(code):
    """All twelve seasonal multipliers for a GIE country code, or None when Eurostat has no
    usable profile — in which case the caller stays on the flat basis rather than inventing one."""
    es = (_store or {}).get("es") or {}
    sh = (es.get("shape") or {}).get(ES_ALIAS.get(code, code))
    return list(sh) if (sh and len(sh) == 12 and all(sh)) else None


def _refresh_es(force=False):
    """Refresh the Eurostat shapes at most once a week. Never raises; a failure keeps the last
    good shapes and is reported, because falling back to a flat year silently would put the
    winter flattery straight back."""
    es = _store.setdefault("es", {"shape": {}, "years": {}, "t": 0,
                                  "from": None, "to": None, "err": None})
    if not force and es.get("shape") and time.time() - (es.get("t") or 0) < ES_TTL:
        return False
    try:
        got = _es_fetch()
    except Exception as e:
        es["err"] = f"{type(e).__name__}: {str(e)[:100]}"
        es["t"] = time.time() - ES_TTL + 3600        # retry in an hour, not a week
        return False
    es.update(got)
    es["err"] = None
    es["t"] = time.time()
    return True

_lock = threading.Lock()
_store = None
_payload = {"status": "building"}
_thread = None
_wake = threading.Event()
_last_error = None
_ng_last = 0.0
_ng_block_until = 0.0
_gie_last = 0.0


class GieKeyError(Exception):
    pass


# ---------------------------------------------------------------- time helpers
def _last_sun(y, mo):
    d = datetime(y, mo, 31, 1, tzinfo=timezone.utc)
    return d - timedelta(days=(d.weekday() + 1) % 7)


def _uk_offset_h(dt):
    """UK clock offset (h) at a UTC instant. Stdlib-only (no tz database on Windows)."""
    return 1 if _last_sun(dt.year, 3) <= dt < _last_sun(dt.year, 10) else 0


def _uk_now():
    n = datetime.now(timezone.utc)
    return n + timedelta(hours=_uk_offset_h(n))


def _gas_day_today():
    """Gas day runs 05:00-05:00 UK clock."""
    return (_uk_now() - timedelta(hours=5)).date().isoformat()


def _add_days(ds, n):
    return (date.fromisoformat(ds) + timedelta(days=n)).isoformat()


def _month_days(y, m):
    return (date(y + (m == 12), 1 if m == 12 else m + 1, 1) - date(y, m, 1)).days


# ────────────────────────── days of cover: the run-down ──────────────────────────
# Dividing stock by ONE month's mean daily use assumes the whole run-down happens in that
# month's weather. On a 52-day European figure started on 29 November that is wrong by 18 %,
# because December (1.43x the yearly mean) and January (1.60x) are both worse than November
# (1.21x). It is not a winter bias either: started in March the same stock reads 22 % LOW, because
# the run-down walks down the far side of the peak. Measured on the EU27 shape, the error runs
# from -23 % (September) to +22 % (March), and only near the turning points is it small
# (Andy, 29 Nov: "if there is 90 days supply, after day 15 you should use the next month").
#
# So the stock is spent day by day at each day's own rate. Stepping month to month would leave a
# visible jump on the 1st — about 15 % between November and December, which on GB's three-day
# figure would look like a fault — so the monthly means are smoothed into a continuous daily
# curve, anchored so that each month still integrates to its published total.
RUNDOWN_CAP = 400             # days; well past any published cover, so the loop always ends


def _mp_daily(monthly, year):
    """A MEAN-PRESERVING daily-rate curve through twelve monthly means. Returns a function
    (gas day ISO) -> rate in the same units as `monthly`, or None when a month is missing.

    Linear interpolation between mid-month anchors is NOT mean-preserving: straight lines cut
    the corner at a turning point, so January came out 3.6 % BELOW January's own published mean —
    flattering the peak, which is the wrong direction for a worst-case metric — and every other
    month was out by 0.5-2.6 %. Instead the monthly totals are integrated into a CUMULATIVE
    curve, a monotone cubic is fitted through the month boundaries, and its derivative is the
    daily rate. Each month's integral is then exactly its published total by construction
    (checked to machine precision across all twelve). The Fritsch-Carlson limiter keeps the
    cumulative curve monotone, so the rate can never swing negative in a steep shoulder month.

    The spline spans three years (previous, this, next) so a run-down crossing 31 December sees
    real neighbours on both sides rather than a cliff at the year end.
    """
    if not monthly or len(monthly) != 12 or not all(monthly):
        return None
    base = date(year - 1, 1, 1)
    xs, ys = [0.0], [0.0]
    for y in (year - 1, year, year + 1):
        for m in range(1, 13):
            nd = _month_days(y, m)
            xs.append(xs[-1] + nd)
            ys.append(ys[-1] + monthly[m - 1] * nd)
    k = len(xs)
    dl = [(ys[i + 1] - ys[i]) / (xs[i + 1] - xs[i]) for i in range(k - 1)]
    mt = [dl[0]] + [(dl[i - 1] + dl[i]) / 2 for i in range(1, k - 1)] + [dl[-1]]
    for i in range(k - 1):
        if dl[i] == 0:
            mt[i] = mt[i + 1] = 0.0
            continue
        a, b = mt[i] / dl[i], mt[i + 1] / dl[i]
        q = a * a + b * b
        if q > 9:
            t = 3.0 / math.sqrt(q)
            mt[i], mt[i + 1] = t * a * dl[i], t * b * dl[i]

    def rate(day_iso):
        d = date.fromisoformat(day_iso)
        x = (d - base).days + 0.5           # the middle of that day
        if x < 0 or x > xs[-1]:
            return monthly[d.month - 1]     # outside the three-year span: the flat month
        i = 0
        while i < k - 2 and x > xs[i + 1]:
            i += 1
        h = xs[i + 1] - xs[i]
        t = (x - xs[i]) / h
        return ((ys[i] * (6 * t * t - 6 * t) + ys[i + 1] * (-6 * t * t + 6 * t)) / h
                + mt[i] * (3 * t * t - 4 * t + 1) + mt[i + 1] * (3 * t * t - 2 * t))

    return rate


def _days_rundown(stock, rate_for, start_iso, cap=RUNDOWN_CAP):
    """Spend `stock` day by day from gas day `start_iso` at `rate_for(day)`, until it runs out.

    Returns (days, empty_day, capped): a fractional day count, the gas day the stock would be
    exhausted on, and whether the walk hit RUNDOWN_CAP instead of emptying. (None, None, False)
    when the rate is unusable, so the caller can fall back rather than print a wrong number.
    """
    if not stock or stock <= 0:
        return (None, None, False)
    left, day, walked = stock, start_iso, 0
    for _ in range(cap):
        r = rate_for(day)
        if not r or r <= 0:
            return (None, None, False)
        if left <= r:
            return (round(walked + left / r, 1), day, False)
        left -= r
        walked += 1
        day = _add_days(day, 1)
    return (float(cap), None, True)


def _last_slot_ep(slots, offset_h):
    """UTC epoch of the most recent local-clock slot (hh, mm) that has passed."""
    now = datetime.now(timezone.utc)
    local = now + timedelta(hours=offset_h)
    best = None
    for back in (0, 1):
        day = (local - timedelta(days=back)).date()
        for hh, mm in slots:
            t = datetime(day.year, day.month, day.day, hh, mm, tzinfo=timezone.utc) - timedelta(hours=offset_h)
            if t <= now and (best is None or t > best):
                best = t
    return best.timestamp() if best else 0


def _f(v):
    try:
        x = float(v)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def _iso(ep):
    return datetime.fromtimestamp(ep, tz=timezone.utc).isoformat(timespec="seconds") if ep else None


# ---------------------------------------------------------------- store
def _load():
    global _store
    if _store is not None:
        return _store
    try:
        s = json.loads(STORE_FILE.read_text())
        if isinstance(s, dict) and isinstance(s.get("ng"), dict):
            _store = s
            return _store
    except Exception:
        pass
    _store = {"ng": {}, "ng_t": 0, "ng_from": None, "deliv": {}, "deliv_t": 0,
              "cargo": {}, "cargo_t": 0,
              "gie": {"eu": {}, "cty": {}, "site": {}, "t": 0, "status": None, "err": None},
              "es": {"shape": {}, "years": {}, "t": 0, "from": None, "to": None, "err": None},
              "key": {"status": None, "checked": None}}
    return _store


def _save():
    s = _store
    cut = _add_days(_gas_day_today(), -NG_KEEP_DAYS)
    for ser in s["ng"].values():
        for d in [d for d in ser if d < cut]:
            del ser[d]
    ccut = _add_days(_gas_day_today(), -(CARGO_FETCH_DAYS + 5))
    for ser in (s.get("cargo") or {}).values():
        for d in [d for d in ser if d < ccut]:
            del ser[d]
    tmp = STORE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(s, separators=(",", ":")))
    tmp.replace(STORE_FILE)


# ---------------------------------------------------------------- keys
def _load_keys():
    try:
        import powercuts
        return dict(powercuts.load_keys())
    except Exception:
        try:
            return dict(json.loads(KEYS_FILE.read_text(encoding="utf-8")))
        except Exception:
            return {}


def _save_keys(keys):
    try:
        import powercuts
        powercuts.save_keys(keys)
        return
    except Exception:
        pass
    tmp = KEYS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(keys, indent=1), encoding="utf-8")
    tmp.replace(KEYS_FILE)


def _gie_key():
    return (_load_keys().get("GIE") or "").strip() or None


# ---------------------------------------------------------------- National Gas
def _ng(ids, fr, to, spacing=NG_SPACING_S):
    """{id: {gas_day: value}} for ids over [fr, to]. Raises on HTTP error."""
    global _ng_last, _ng_block_until
    if time.time() < _ng_block_until:
        raise RuntimeError("National Gas rate limit back-off")
    wait = spacing - (time.time() - _ng_last)
    if wait > 0:
        time.sleep(wait)
    body = json.dumps({"fromDate": fr, "toDate": to, "publicationIds": list(ids),
                       "latestValue": "Y"}).encode()
    req = urllib.request.Request(NG_URL, data=body,
                                 headers={**UA, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            data = json.loads(r.read())
    except urllib.error.HTTPError as e:
        if e.code == 429:
            _ng_block_until = time.time() + NG_BLOCK_S
        raise
    finally:
        _ng_last = time.time()
    out = {}
    for blk in data or []:
        ser = out.setdefault(blk.get("publicationId"), {})
        for p in blk.get("publications") or []:
            d = str(p.get("applicableFor") or "")[:10]
            v = _f(p.get("value"))
            if d and v is not None:
                ser[d] = v
    return out


def _ng_fetch(ids, fr, to, into, spacing=NG_SPACING_S):
    for i in range(0, len(ids), NG_IDS_PER_CALL):
        got = _ng(ids[i:i + NG_IDS_PER_CALL], fr, to, spacing)
        for pid, ser in got.items():
            into.setdefault(pid, {}).update(ser)


def _refresh_ng(force=False):
    s = _store
    today = _gas_day_today()
    # Per-terminal LNG inflow runs on its own 6-hourly clock rather than the main refresh's
    # publication slots, so a restart picks it up straight away instead of waiting for the next one.
    got = False
    if force or time.time() - s.get("cargo_t", 0) > 6 * 3600:
        s.setdefault("cargo", {})
        _ng_fetch(CARGO_IDS, _add_days(today, -CARGO_FETCH_DAYS), _add_days(today, 1), s["cargo"])
        s["cargo_t"] = time.time()
        got = True
    due = force or not s["ng_t"] or s["ng_t"] < _last_slot_ep(NG_SLOTS_UK, _uk_offset_h(datetime.now(timezone.utc))) \
        or time.time() - s["ng_t"] > 6 * 3600
    if not due:
        return got
    target = _add_days(today, -NG_BACKFILL_DAYS)
    if not s.get("ng_from") or s["ng_from"] > target:
        # first run: backfill newest-first in year-long chunks, saving progress after each
        # chunk so a rate-limit stop resumes where it left off instead of starting again
        b = _add_days(s["ng_from"], -1) if s.get("ng_from") else _add_days(today, 1)
        while b > target:
            if (date.fromisoformat(b) - date.fromisoformat(target)).days < 30:
                s["ng_from"] = target           # a few days short of the target: not worth a fetch
                break
            a = max(_add_days(b, -364), target)
            _ng_fetch(FLOW_IDS, a, b, s["ng"], NG_BACKFILL_SPACING_S)
            s["ng_from"] = a
            _save()
            b = _add_days(a, -1)
    else:
        _ng_fetch(FLOW_IDS, _add_days(today, -12), _add_days(today, 1), s["ng"])
    if time.time() - s.get("deliv_t", 0) > 6 * 3600:
        _ng_fetch(DELIV_IDS, _add_days(today, -6), _add_days(today, 1), s["deliv"])
        s["deliv_t"] = time.time()
    s["ng_t"] = time.time()
    return True


# ---------------------------------------------------------------- GIE
def _gie(params, key, one_page=False, timeout=60):
    """All pages of an AGSI query (or just the first). Raises GieKeyError if the key is refused."""
    global _gie_last
    rows, page = [], 1
    while True:
        wait = GIE_SPACING_S - (time.time() - _gie_last)
        if wait > 0:
            time.sleep(wait)
        q = dict({"size": 300}, **params, page=page)
        req = urllib.request.Request(GIE_URL + "?" + urllib.parse.urlencode(q),
                                     headers={**UA, "x-key": key})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                d = json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise GieKeyError("GIE refused the key")
            raise
        finally:
            _gie_last = time.time()
        if isinstance(d, dict) and str(d.get("error") or "").lower().startswith("access denied"):
            raise GieKeyError(d.get("message") or "GIE refused the key")
        rows += d.get("data") or []
        if one_page or page >= int(d.get("last_page") or 1):
            return rows
        page += 1


def _keep(rows):
    out = {}
    for r in rows:
        d = str(r.get("gasDayStart") or "")[:10]
        if d:
            out[d] = {k: r.get(k) for k in GIE_FIELDS}
    return out


def _gie_backfill(key, g, today):
    """Older country history, back to GIE_COUNTRY_FROM, so each country has the same six winters as
    the EU series and the forecast can use its own analogue years. Runs on its own clock rather than
    GIE's publication slots: there is nothing to wait for, the data is years old, and a new install
    should not sit for half a day with no forecast. Fetched newest-first in chunks within a time
    budget, with the oldest date already asked for held in cty_from (not inferred from the data, so a
    country that simply published nothing in a window is not retried forever) and saved after each
    chunk, so a rate-limit stop or a restart resumes where it left off. Returns True if it fetched."""
    if time.time() - (g.get("bf_t") or 0) < GIE_BACKFILL_EVERY_S:
        return False
    done = g.setdefault("cty_from", {})
    todo = [c for c, _n in COUNTRIES
            if (done.get(c) or (min(g["cty"][c]) if g["cty"].get(c) else None) or "9") > GIE_COUNTRY_FROM]
    if not todo:
        return False
    g["bf_t"] = time.time()
    t_end = time.time() + GIE_BACKFILL_S
    got = False
    for code in todo:
        while time.time() < t_end:
            ser = g["cty"].setdefault(code, {})
            edge = done.get(code) or (min(ser) if ser else today)
            if edge <= GIE_COUNTRY_FROM:
                break
            to = _add_days(edge, -1)
            fr = max(GIE_COUNTRY_FROM, _add_days(to, -GIE_COUNTRY_DAYS))
            ser.update(_keep(_gie({"country": code, "from": fr, "to": to}, key)))
            done[code] = fr
            got = True
            _save()
    return got


def _refresh_gie(force=False):
    g = _store["gie"]
    key = _gie_key()
    if not key:
        g["status"], g["err"] = "no_key", None
        return False
    back = False
    try:
        back = _gie_backfill(key, g, date.today().isoformat())
    except GieKeyError as e:
        g["status"], g["err"] = "bad_key", str(e)
        return False
    except Exception as e:
        g["status"], g["err"] = "error", f"{type(e).__name__}: {e}"
    slot = _last_slot_ep(GIE_SLOTS_BRU, _uk_offset_h(datetime.now(timezone.utc)) + 1)
    retry = g["status"] in ("error", "bad_key", "no_key", None) and time.time() - g["t"] > 1800
    due = force or not g["t"] or g["t"] < slot or retry or time.time() - g["t"] > 12 * 3600
    if not due:
        return back
    today = date.today().isoformat()
    try:
        last = max(g["eu"]) if g["eu"] else None
        fr = _add_days(last, -10) if last else GIE_EU_FROM
        g["eu"].update(_keep(_gie({"type": "eu", "from": fr, "to": today}, key)))
        for code, _name in COUNTRIES:
            ser = g["cty"].setdefault(code, {})
            fr = _add_days(max(ser), -10) if ser else _add_days(today, -GIE_COUNTRY_DAYS)
            ser.update(_keep(_gie({"country": code, "from": fr, "to": today}, key)))
        for s in SITES:
            if s[6]:
                ser = g["site"].setdefault(s[0], {})
                ser.update(_keep(_gie({"country": "GB*", "company": s[6][0], "facility": s[6][1],
                                       "from": _add_days(today, -30), "to": today}, key)))
        g["status"], g["err"] = "ok", None
        _store["key"] = {"status": "ok", "checked": _iso(time.time())}
    except GieKeyError as e:
        g["status"], g["err"] = "bad_key", str(e)
        _store["key"] = {"status": "bad_key", "checked": _iso(time.time())}
    except Exception as e:
        g["status"], g["err"] = "error", f"{type(e).__name__}: {e}"
    g["t"] = time.time()
    return True


# ---------------------------------------------------------------- UK estimate
def _rough_paused(ng, today):
    s = next(x for x in SITES if x[0] == "rough")
    cut = _add_days(today, -365)
    tot = sum(abs(v) for pid in (s[2], s[3]) for d, v in (ng.get(pid) or {}).items() if d >= cut)
    return tot < 1e6            # under 1 GWh moved in a year


def _cap_gwh(site, gie_sites):
    """(capacity GWh, source) — GIE working gas volume if it reports, else Ofgem."""
    key, mcm = site[0], site[5]
    ser = gie_sites.get(key) or {}
    if ser:
        w = _f(ser[max(ser)].get("workingGasVolume"))
        if w:
            return w * 1000, "GIE"
    if mcm:
        return mcm * GWH_PER_MCM, "Ofgem Jan 2025"
    return None, None


def _estimate(ng, gie_sites, today):
    """Per-site stock ranges at the start of the latest stock day. None if data short."""
    stock = ng.get(STOCK_ID) or {}
    if not stock:
        return None
    end = max(stock)
    T = stock[end] / 1e6                       # GWh, start of gas day `end`
    start = _add_days(end, -EST_WINDOW_DAYS)
    days = []
    d = start
    while d < end:
        days.append(d)
        d = _add_days(d, 1)
    paused = _rough_paused(ng, today)
    sites = [s for s in SITES if not (s[0] == "rough" and paused)]
    rows = []
    for s in sites:
        inj, wd = ng.get(s[2]) or {}, ng.get(s[3]) or {}
        F, c, mn, mx = [0.0], 0.0, 0.0, 0.0
        for d in days:
            c += ((inj.get(d) or 0) - (wd.get(d) or 0)) / 1e6
            F.append(c)
            mn, mx = min(mn, c), max(mx, c)
        cap, src = _cap_gwh(s, gie_sites)
        lo = -mn
        if cap is None:                          # unknown capacity: as small as the flows allow
            cap, src = mx - mn, "observed swing"
        hi = cap - mx
        tight = lo > hi
        if tight:                                # flows swing wider than the capacity figure
            lo = hi = (lo + hi) / 2
        rows.append({"s": s, "cap": cap, "src": src, "L": lo + c, "H": hi + c, "tight": tight})
    EL, EH = sum(r["L"] for r in rows), sum(r["H"] for r in rows)
    a = 0.5 if EH - EL < 1e-9 else max(0.0, min(1.0, (T - EL) / (EH - EL)))
    out = []
    for r in rows:
        others_L, others_H = EL - r["L"], EH - r["H"]
        lo = max(r["L"], T - others_H)
        hi = min(r["H"], T - others_L)
        if lo > hi:
            lo = hi = r["L"] + a * (r["H"] - r["L"])
        est = min(max(r["L"] + a * (r["H"] - r["L"]), lo), hi)
        out.append({"key": r["s"][0], "name": r["s"][1], "cap_gwh": r["cap"], "cap_src": r["src"],
                    "lo_gwh": lo, "hi_gwh": hi, "est_gwh": est, "tight": r["tight"]})
    # reconciliation: daily stock change vs the sum of site flows
    n_ok = n = 0
    for d in days:
        nd = _add_days(d, 1)
        if d in stock and nd in stock:
            net = sum(((ng.get(s[2]) or {}).get(d) or 0) - ((ng.get(s[3]) or {}).get(d) or 0) for s in sites) / 1e6
            n += 1
            n_ok += abs((stock[nd] - stock[d]) / 1e6 - net) <= 5
    cap_tot = sum(r["cap_gwh"] for r in out if r["cap_src"] != "observed swing")
    return {"stock_day": end, "stock_gwh": T, "cap_gwh": cap_tot, "sites": out,
            "fit": "inside" if EL <= T <= EH else "outside", "rough_paused": paused,
            "reconcile": {"days": n, "within_5gwh": n_ok}}


def _gie_stale(key, gie_sites, ng):
    ser = gie_sites.get(key) or {}
    if len(ser) < STALE_GIE_DAYS:
        return None
    ds = sorted(ser)[-STALE_GIE_DAYS:]
    vals = {ser[d].get("full") for d in ds}
    if len(vals) > 1:
        return False
    s = next(x for x in SITES if x[0] == key)
    moved = sum(abs(((ng.get(s[2]) or {}).get(d) or 0)) + abs(((ng.get(s[3]) or {}).get(d) or 0)) for d in ds) / 1e6
    return moved > 50


def _build_uk():
    s = _store
    ng, gsites = s["ng"], s["gie"]["site"]
    today = _gas_day_today()
    est = _estimate(ng, gsites, today)
    if not est:
        return None
    flow_day = max((d for d in (ng.get(SITES[0][2]) or {})), default=None)
    by = {r["key"]: r for r in est["sites"]}
    sites = []
    for site in SITES:
        key = site[0]
        inj = (ng.get(site[2]) or {}).get(flow_day)
        wd = (ng.get(site[3]) or {}).get(flow_day)
        dser = s["deliv"].get(site[4]) or {}
        deliv = dser[max(dser)] / 1e6 if dser else None
        row = {"key": key, "name": site[1], "live_names": list(site[7]),
               "inj_gwh": None if inj is None else round(inj / 1e6, 1),
               "wd_gwh": None if wd is None else round(wd / 1e6, 1),
               "flow_day": flow_day, "deliv_gwh_d": None if deliv is None else round(deliv, 1)}
        if key == "rough" and est["rough_paused"]:
            row.update({"state": "paused", "note": "storage paused (Centrica, 2025); live flow is production"})
        elif key in by:
            e = by[key]
            cap = e["cap_gwh"] if e["cap_src"] != "observed swing" else None
            row.update({
                "state": "est", "cap_gwh": round(cap) if cap else None, "cap_src": e["cap_src"],
                "est_gwh": round(e["est_gwh"]), "lo_gwh": round(e["lo_gwh"]), "hi_gwh": round(e["hi_gwh"]),
                "lo_pct": round(100 * e["lo_gwh"] / cap) if cap else None,
                "hi_pct": round(100 * e["hi_gwh"] / cap) if cap else None,
                "est_pct": round(100 * e["est_gwh"] / cap) if cap else None,
                "tight": e["tight"],
                "days_at_max": round(e["est_gwh"] / deliv, 1) if deliv else None})
            if e["cap_src"] == "observed swing":
                row["note"] = "capacity not published; range from its own flows"
        ser = gsites.get(key) or {}
        if ser:
            gd = max(ser)
            row["gie"] = {"pct": _f(ser[gd].get("full")), "gas_day": gd,
                          "stale": _gie_stale(key, gsites, ng), "status": ser[gd].get("status")}
        sites.append(row)
    lst = ng.get(LNG_STOCK) or {}
    lin = ng.get(LNG_IN) or {}
    lout = ng.get(LNG_OUT) or {}
    lday = max(lst) if lst else None
    in_day = max(lin) if lin else None
    cargo = [(d, v) for d, v in lin.items() if v > 1e8]
    last_cargo = max(cargo) if cargo else None
    out_day = max(lout) if lout else None
    # LNG inflow/outflow rows are dated the day AFTER the gas day they cover (the stock change
    # D -> D+1 matches the flow dated D+1 on 729 of 730 days, checked 28 Oct 2026), so the
    # gas day reported is the row's date minus one.
    lng = {"stock_gwh": round(lst[lday] / 1e6) if lday else None, "stock_day": lday,
           "inflow_gwh": round(lin[in_day] / 1e6, 1) if in_day else None,
           "inflow_day": _add_days(in_day, -1) if in_day else None,
           "last_cargo": {"day": _add_days(last_cargo[0], -1), "gwh": round(last_cargo[1] / 1e6)} if last_cargo else None,
           "outflow_gwh": round(lout[out_day] / 1e6, 1) if out_day else None,
           "outflow_day": _add_days(out_day, -1) if out_day else None}
    if lng["stock_gwh"] and lng["outflow_gwh"]:
        lng["days_at_sendout"] = round(lng["stock_gwh"] / lng["outflow_gwh"], 1)
    lng["terminals"] = _lng_terminals(_gas_day_today())
    lng["window_days"] = CARGO_WINDOW_DAYS
    # Tank stock over the same window as the strip, oldest first, for the box's sparkline. The
    # rows carry the same D+1 dating as the rest of the LNG set, so each is shifted back a day.
    ser = sorted((_add_days(d, -1), v / 1e6) for d, v in lst.items())[-CARGO_WINDOW_DAYS:]
    if len(ser) >= 7:
        lng["stock_series"] = [round(v, 1) for _, v in ser]
        lng["stock_from"] = ser[0][0]
        lng["stock_to"] = ser[-1][0]
    # The aggregate "last cargo" is the UK-wide net for that gas day, so it nets a terminal taking
    # a cargo against the others drawing their tanks down and understates the cargo. Prefer the
    # terminal's own tank gain when the per-terminal series is in.
    best = None
    for t in lng["terminals"]:
        if t["cargoes"] and (best is None or t["cargoes"][-1]["end"] > best[1]["end"]):
            best = (t, t["cargoes"][-1])
    if best:
        lng["last_cargo"] = {"day": best[1]["end"], "gwh": best[1]["gwh"],
                             "terminal": best[0]["name"], "days": best[1]["days"],
                             "start": best[1]["start"]}
    deliv_tot = sum(r["deliv_gwh_d"] or 0 for r in sites if r.get("state") == "est")
    # Days of cover on a TWELVE-MONTH average flatters every winter month and punishes every
    # summer one. Over the history held, January runs 73 % above the year's mean and July 43 %
    # below, so the November figure read 4.7 days when the month's own demand makes it 3.3, and
    # January would read 4.7 against a true 2.7 (Andy, 29 Nov). GB has daily NTS demand, so it
    # does not have to average over a year: take the SAME CALENDAR MONTH across everything held
    # (NG_KEEP_DAYS = 800, so two of most months now and more as the store accumulates). The
    # twelve-month figure is kept alongside it, because GIE gives the other countries' use as an
    # ANNUAL average and nothing published lets that be made seasonal — so the column is only
    # like-for-like on the yearly basis, and the page says so.
    dem = ng.get(DEMAND_ID) or {}
    dd = sorted(dem)[-365:]
    yr = sum(dem[d] for d in dd) / len(dd) / 1e6 if len(dd) >= 300 else None       # GWh/d
    mk = _gas_day_today()[5:7]
    md = [d for d in dem if d[5:7] == mk]
    mon = sum(dem[d] for d in md) / len(md) / 1e6 if len(md) >= MONTH_MIN_DAYS else None
    avg = mon or yr
    yrs = len({d[:4] for d in md})
    basis = (f"NTS demand in {_MONTH_NAMES[int(mk) - 1]}, average of {len(md)} day"
             f"{'' if len(md) == 1 else 's'}"
             f"{f' across {yrs} years' if yrs > 1 else ''} (incl. exports)") if mon else (
             f"NTS demand, average of the last {len(dd)} days (incl. exports) \u2014 "
             f"too few days of this month held yet" if yr else None)
    # Every calendar month's own mean, for the run-down curve. NG_KEEP_DAYS = 800 covers each
    # month about twice over, which is enough for a shape but thin enough that one cold December
    # moves that month's mean — said plainly in the basis string rather than papered over by
    # widening the window, which would blend in years with different demand levels.
    monthly = []
    for i in range(1, 13):
        mkey = f"{i:02d}"
        mv = [v for d, v in dem.items() if d[5:7] == mkey]
        monthly.append(round(sum(mv) / len(mv) / 1e6, 1) if len(mv) >= MONTH_MIN_DAYS else None)
    return {"avg_use_gwh_d": round(avg) if avg else None,
            "avg_use_monthly": monthly,
            "avg_use_months_held": sum(1 for x in monthly if x),
            "avg_use_days": round(est["stock_gwh"] / avg, 1) if avg else None,
            "avg_use_basis": basis,
            "avg_use_month": _MONTH_NAMES[int(mk) - 1] if mon else None,
            "avg_use_gwh_d_yr": round(yr) if yr else None,
            "avg_use_days_yr": round(est["stock_gwh"] / yr, 1) if yr else None,
            "stock_day": est["stock_day"], "stock_gwh": round(est["stock_gwh"]),
            "cap_gwh": round(est["cap_gwh"]),
            "pct": round(100 * est["stock_gwh"] / est["cap_gwh"]) if est["cap_gwh"] else None,
            "pct_basis": "National Gas stock / site capacities (GIE or Ofgem)",
            "rough_paused": est["rough_paused"], "fit": est["fit"], "reconcile": est["reconcile"],
            "deliv_gwh_d": round(deliv_tot), "deliv_mcm_d": round(deliv_tot / GWH_PER_MCM, 1),
            "sites": sites, "lng": lng, "est_window_days": EST_WINDOW_DAYS}


# ---------------------------------------------------------------- EU
def _lng_terminals(today):
    """Per-terminal unloading episodes, with days unloading this window and the window before.

    A row dated D reports gas day D-1, so every date is shifted back a day. Consecutive gas days on
    which a terminal's tanks gained more than CARGO_JOIN_GWH form one episode, and an episode is
    kept only if its total passes CARGO_KEEP_GWH: joining on a low bar keeps a thin unloading day
    with its own episode, while the total throws out tank accounting and boil-off.

    The published figure is NET of that day's send-out (National Gas nets a terminal's inflow and
    outflow against each other), so it reads under the cargo itself. "gross" adds back the
    terminal's typical send-out over those days, taken from the days either side; it is an estimate
    and the UI says so. There is no ship record in this feed, so an episode is days of unloading,
    not a count of ships: two cargoes back to back look like one long episode.
    """
    cargo = _store.get("cargo") or {}
    end = None
    for _k, _n, pid, _o in LNG_TERMINALS:
        for d in (cargo.get(pid) or {}):
            gd = _add_days(d, -1)
            if end is None or gd > end:
                end = gd
    if end is None:
        return []
    first = _add_days(end, -(CARGO_WINDOW_DAYS - 1))              # oldest gas day on the strip
    pfirst = _add_days(end, -(2 * CARGO_WINDOW_DAYS - 1))         # oldest of the window before it
    out = []
    for key, name, pid, opid in LNG_TERMINALS:
        ser = {_add_days(d, -1): v / 1e6 for d, v in (cargo.get(pid) or {}).items()}
        osr = {_add_days(d, -1): v / 1e6 for d, v in (cargo.get(opid) or {}).items()}
        eps, cur = [], []
        for d in sorted(ser):
            if ser[d] > CARGO_JOIN_GWH:
                if cur and _add_days(cur[-1][0], 1) != d:
                    eps.append(cur); cur = []
                cur.append((d, ser[d]))
            elif cur:
                eps.append(cur); cur = []
        if cur:
            eps.append(cur)
        eps = [e for e in eps if sum(v for _, v in e) > CARGO_KEEP_GWH]
        rows, days, prev, win_gwh, prev_gwh = [], 0, 0, 0.0, 0.0
        for e in eps:
            net = sum(v for _, v in e)
            # send-out over the episode, from the days either side of it: a terminal's send-out
            # swings with the season, so the window's own median would read far too low in winter
            near = []
            for k in range(1, 4):
                for d in (_add_days(e[0][0], -k), _add_days(e[-1][0], k)):
                    v = osr.get(d)
                    if v and v > 1:
                        near.append(v)
            near.sort()
            gross = net + (near[len(near) // 2] if near else 0.0) * len(e)
            if e[-1][0] >= first:
                days += len(e); win_gwh += net
                rows.append({"start": e[0][0], "end": e[-1][0], "days": len(e), "gwh": round(net),
                             "gross": round(gross), "multi": gross >= 1.6 * CARGO_TYPICAL_GWH})
            elif e[-1][0] >= pfirst:
                prev += len(e); prev_gwh += net
        out.append({"key": key, "name": name, "cargoes": rows, "days": days, "prev_days": prev,
                    "gwh": round(win_gwh), "prev_gwh": round(prev_gwh),
                    "last_day": rows[-1]["end"] if rows else None})
    return out


def _gie_row(r, code=None):
    """One GIE row. `days` is a day-by-day RUN-DOWN of the stock along the country's own seasonal
    demand curve, so a figure that reaches into December and January is spent at December and
    January rates. `empty_day` is the gas day it would be exhausted on — more use than the count
    for a long figure. `days_month` (flat, this month) and `days_yr` (flat, annual) are kept
    beside it so the three bases can be compared, and where Eurostat has no profile for the
    country all three collapse to the annual figure and `use_shape` is None, so the page can say
    which basis a row is on rather than mixing them silently."""
    st, w = _f(r.get("gasInStorage")), _f(r.get("workingGasVolume"))
    inj, wd, cons = _f(r.get("injection")), _f(r.get("withdrawal")), _f(r.get("consumption"))
    daily = (cons / 365) if cons else None
    sh = _es_shape(code, _gas_day_today()[5:7]) if code else None
    sh12 = _es_monthly(code) if code else None
    days_yr = round(st / daily, 1) if st and daily else None
    days_month = round(st / (daily * sh), 1) if (st and daily and sh) else days_yr
    days, empty_day, capped = days_month, None, False
    if st and daily and sh12:
        today = _gas_day_today()
        rate = _mp_daily([daily * x for x in sh12], int(today[:4]))
        if rate:
            d, e, c = _days_rundown(st, rate, today)
            if d is not None:
                days, empty_day, capped = d, e, c
    return {"full": _f(r.get("full")), "stock_twh": st, "wgv_twh": w,
            "net_gwh_d": None if inj is None or wd is None else round(inj - wd, 1),
            "cons_twh_y": cons,
            "days": days, "days_month": days_month, "days_yr": days_yr,
            "empty_day": empty_day, "days_capped": capped,
            "use_shape": round(sh, 2) if sh else None,
            "status": r.get("status")}


# ---------------------------------------------------------------- storage forecast
# Where each country's storage is heading, from its own past winters. For every one of the last
# FC_SEASONS seasons, the day-by-day change in % full from this same calendar date onward is
# replayed from today's level: that carries the real shape of a winter, including the spring
# refill, rather than a straight line. Each analogue's withdrawals (not its injections) are scaled
# by how this season's drawdown so far compares with the same stretch of that year, so a cold or
# mild start is carried forward. The median of the analogues is the central line and their spread
# is the band, padded by FC_PAD * sqrt(days/130) — fitted on a 36 country-year backtest of
# forecasts made on 12 November, which gives 89-100% coverage of what actually happened at every
# horizon from a week to five months, a median error of 10 days on the date of the minimum and
# 9.4 points on its level. Near dates are tight, distant ones are not: that is the honest shape.
FC_SEASONS = 6                # analogue winters
FC_HORIZON = 400              # days projected, far enough to pass the spring minimum
FC_PAD = 10.0                 # band padding in points at 130 days, scaled by sqrt(days/130)
FC_EMPTY_PCT = 0.5            # at or below this the store is called exhausted
FC_FLAT_PCT = 1.0             # the bottom is flat for weeks, so the date is the earliest within this
FC_WATCH_D = 93               # below FC_LOW_PCT inside this many days: watch
FC_ALARM_D = 31               # ...inside this many days: alarm
FC_LOW_PCT = 5.0              # the level that raises them


def _fc_pct(ser, d):
    """% full on a date, tolerating a gap of a day or two either side."""
    for k in range(0, 4):
        for dd in (_add_days(d, -k), _add_days(d, k)):
            r = ser.get(dd)
            if r and _f(r.get("full")) is not None:
                return _f(r.get("full"))
    return None


def _forecast_country(ser, today):
    """Project one country's % full forward. None when there is too little history."""
    now = _fc_pct(ser, today)
    if now is None:
        return None
    t = date.fromisoformat(today)
    oct1 = date(t.year if t.month >= 10 else t.year - 1, 10, 1).isoformat()
    sofar = (_fc_pct(ser, oct1) or now) - now          # this season's drawdown so far, in points
    trajs = []
    for y in range(t.year - FC_SEASONS, t.year):
        try:
            a = t.replace(year=y)
        except ValueError:                             # 29 Feb
            a = date(y, 2, 28)
        base = _fc_pct(ser, a.isoformat())
        if base is None:
            continue
        ao = date(y if t.month >= 10 else y - 1, 10, 1).isoformat()
        asofar = (_fc_pct(ser, ao) or base) - base
        pace = max(0.6, min(1.6, sofar / asofar)) if asofar > 1 else 1.0
        v, prev, out, raw = now, base, [], []
        for k in range(1, FC_HORIZON + 1):
            cur = _fc_pct(ser, (a + timedelta(days=k)).isoformat())
            if cur is None:
                out.append(v)
                raw.append(raw[-1] if raw else base)
                continue
            inc = cur - prev
            prev = cur
            v = max(0.0, v + (inc * pace if inc < 0 else inc))
            out.append(v)
            raw.append(cur)
        if len(out) == FC_HORIZON:
            # the same winter scaled instead of shifted: today's level times that winter's own
            # proportion of its starting level. The two agree while today's level is inside the
            # range of past starts and part company outside it, which is the honest signal that
            # the projection is being extrapolated rather than interpolated.
            trajs.append((y, round(pace, 2), out, base, [now * (r / base) for r in raw]))
    if len(trajs) < 2:
        return None
    n = len(trajs)
    starts = [tr[3] for tr in trajs]
    r_lo, r_hi = min(starts), max(starts)
    # Below every start in the record there is nothing to interpolate between: a drawdown measured
    # in points from a much fuller store, subtracted from today's, runs the projection to the floor
    # by construction. The central line is left alone - it still backtests best where the model is
    # inside its range - but the band is widened to span the scaled reading too, so the figure is
    # shown as uncertain rather than confidently near zero.
    out_below = now < r_lo - 0.01
    med = lambda col: (col[n // 2] if n % 2 else (col[n // 2 - 1] + col[n // 2]) / 2)
    mid, lo, hi, alt = [], [], [], []
    for k in range(FC_HORIZON):
        col = sorted(tr[2][k] for tr in trajs)
        pcol = sorted(tr[4][k] for tr in trajs)
        pad = FC_PAD * math.sqrt((k + 1) / 130.0)
        mid.append(round(med(col), 2))
        alt.append(med(pcol))
        pool = col + (pcol if out_below else [])
        lo.append(round(max(0.0, min(pool) - pad), 2))
        hi.append(round(min(100.0, max(pool) + pad), 2))
    day = lambda k: _add_days(today, k + 1)
    vmin = min(mid)
    # The bottom is flat for weeks, so the date of the minimum is not a single day. Take the
    # earliest day within FC_FLAT_PCT of it and carry the whole window for the tooltip.
    flat = [k for k in range(FC_HORIZON) if mid[k] <= vmin + FC_FLAT_PCT]
    kmin, kmin_last = flat[0], flat[-1]
    # Storage already filling: the projection only goes up from here, so there is no minimum
    # ahead to report and the useful number is where the refill gets to.
    vmax = max(mid)
    kpk = next(k for k in range(FC_HORIZON) if mid[k] >= vmax - FC_FLAT_PCT)
    filling = kmin <= 6 and vmax > now + 2
    ex = next((k for k in range(FC_HORIZON) if mid[k] <= FC_EMPTY_PCT), None)
    exw = next((k for k in range(FC_HORIZON) if lo[k] <= FC_EMPTY_PCT), None)
    low = next((k for k in range(FC_HORIZON) if mid[k] < FC_LOW_PCT), None)
    state = ("alarm" if low is not None and low < FC_ALARM_D else
             "watch" if low is not None and low < FC_WATCH_D else "ok")
    pts = [k for k in range(FC_HORIZON) if k < 31 or k % 7 == 0 or k in (kmin, kpk)]
    return {
        "filling": filling,
        "min_pct": mid[kmin], "min_date": day(kmin), "min_date_last": day(kmin_last),
        "min_flat_days": kmin_last - kmin + 1,
        "min_lo": lo[kmin], "min_hi": hi[kmin],
        "peak_pct": mid[kpk], "peak_date": day(kpk),
        "exhaust": day(ex) if ex is not None else None,
        "exhaust_worst": day(exw) if exw is not None else None,
        "low_date": day(low) if low is not None else None,
        "low_days": low if low is not None else None,
        "state": state,
        "out_of_range": out_below,
        "range_lo": round(r_lo, 1), "range_hi": round(r_hi, 1),
        "alt_min_pct": round(min(alt), 1),
        "analogues": [[tr[0], tr[1]] for tr in trajs],
        "from": today, "now_pct": round(now, 2),
        "series": [[day(k), mid[k], lo[k], hi[k]] for k in pts],
    }


def _same_day(ser, d, years):
    try:
        k = date.fromisoformat(d).replace(year=date.fromisoformat(d).year - years).isoformat()
    except ValueError:                      # 29 Feb
        k = _add_days(d, -365 * years)
    r = ser.get(k)
    return _f(r.get("full")) if r else None


def _build_eu():
    g = _store["gie"]
    base = {"status": g["status"], "error": g["err"], "fetched": _iso(g["t"])}
    eu = g["eu"]
    if not eu:
        return base
    last = max(eu)
    cur = _gie_row(eu[last], ES_EU_CODE)
    past = [v for v in (_same_day(eu, last, y) for y in range(1, 6)) if v is not None]
    cur.update({"gas_day": last, "ly": _same_day(eu, last, 1),
                "band_lo": min(past) if past else None, "band_hi": max(past) if past else None,
                "band_mean": round(sum(past) / len(past), 2) if past else None})
    trend = []
    d = _add_days(last, -364)
    while d <= last:
        r = eu.get(d)
        pv = [v for v in (_same_day(eu, d, y) for y in range(1, 6)) if v is not None]
        # [date, this year, 5-yr min, 5-yr max, 5-yr mean, 1 yr ago, 2 yrs ago, ... 5 yrs ago]
        trend.append([d, _f(r.get("full")) if r else None,
                      min(pv) if pv else None, max(pv) if pv else None,
                      round(sum(pv) / len(pv), 2) if pv else None]
                     + [_same_day(eu, d, y) for y in range(1, 6)])
        d = _add_days(d, 1)
    countries = []
    for code, name in COUNTRIES:
        ser = g["cty"].get(code) or {}
        if not ser:
            continue
        cd = max(ser)
        row = _gie_row(ser[cd], code)
        row.update({"code": code, "name": name, "gas_day": cd, "ly": _same_day(ser, cd, 1)})
        fc = _fc_cached(code, ser, cd)
        if fc:
            row["forecast"] = fc
        countries.append(row)
    countries.sort(key=lambda r: -(r["full"] or 0))
    age = (date.fromisoformat(_gas_day_today()) - date.fromisoformat(last)).days
    es = _store.get("es") or {}
    base.update({"eu": cur, "trend": trend, "countries": countries, "stale": age > 3,
                 "seasonal": {"method": "run-down",
                              "month": _MONTH_NAMES[int(_gas_day_today()[5:7]) - 1],
                              "from": es.get("from"), "to": es.get("to"),
                              "countries": len(es.get("shape") or {}),
                              "source": "Eurostat nrg_cb_gasm, inland consumption, complete years only",
                              "error": es.get("err")}})
    return base


_fc_cache = {}


def _fc_cached(code, ser, gas_day):
    """One forecast per country per gas day: the projection only moves when the data does. The key
    carries how much history there is as well as the day, so a forecast worked out before the
    backfill had finished - too little history, so None - is not held until tomorrow."""
    key = (gas_day, len(ser))
    hit = _fc_cache.get(code)
    if hit and hit[0] == key:
        return hit[1]
    try:
        fc = _forecast_country(ser, gas_day)
    except Exception:
        fc = None
    _fc_cache[code] = (key, fc)
    return fc


# ---------------------------------------------------------------- build / loop
def _build():
    global _payload
    uk = _build_uk()
    eu = _build_eu()
    _payload = {"status": "ok" if uk else "building", "generated": _iso(time.time()),
                "uk": uk, "eu": eu, "ng_fetched": _iso(_store["ng_t"]),
                "key": gie_key_status()}


def _ensure_demand():
    """One year of NTS demand, fetched once (one request) if the store lacks it, e.g. after an
    upgrade from 261028.1; afterwards it updates with the other daily items."""
    global _demand_tried
    if len(_store["ng"].get(DEMAND_ID) or {}) >= 300 or time.time() - _demand_tried < 3600:
        return False
    _demand_tried = time.time()
    today = _gas_day_today()
    _ng_fetch([DEMAND_ID], _add_days(today, -366), _add_days(today, 1), _store["ng"])
    return True


def refresh_once(force=False):
    global _last_error
    with _lock:
        _load()
        if _payload.get("status") == "building" and _store["ng"]:
            _build()          # serve the saved figures at once after a restart, then refresh
        changed = False
        try:
            changed |= _refresh_ng(force)
        except Exception as e:
            _last_error = f"National Gas: {type(e).__name__}: {e}"
        try:
            changed |= _ensure_demand()
        except Exception as e:
            _last_error = f"National Gas demand: {type(e).__name__}: {e}"
        try:
            changed |= _refresh_gie(force)
        except Exception as e:
            _last_error = f"GIE: {type(e).__name__}: {e}"
        try:
            changed |= _refresh_es(force)
        except Exception as e:
            _last_error = f"Eurostat: {type(e).__name__}: {e}"
        if changed:
            try:
                _save()
            except Exception as e:
                _last_error = f"save: {e}"
        _build()


def _loop():
    while True:
        try:
            refresh_once()
        except Exception as e:     # never let the thread die
            global _last_error
            _last_error = f"{type(e).__name__}: {e}"
        _wake.wait(LOOP_S)
        _wake.clear()


def _kick():
    global _thread
    if _thread is None or not _thread.is_alive():
        _thread = threading.Thread(target=_loop, name="gas-storage", daemon=True)
        _thread.start()


def _uk_rate(monthly, curve, year, bias=0.0):
    """(gas day ISO) -> GB NTS demand in GWh/d: the PUBLISHED FORECAST where it reaches, and the
    seasonal curve beyond it.

    GB holds about three days of storage, which is wholly inside National Gas's seven-day forecast
    horizon, so in normal running no part of the GB answer is climatology — the seasonal curve is
    the fallback past day seven, and only bites if Rough returns and cover goes to weeks.

    `bias` shifts every forecast day by that many confidence intervals, COHERENTLY: gas demand
    forecast error is weather-driven, so a cold spell carries every day in the window the same
    way. Treating the days as independent would narrow the band by sqrt(n) and understate exactly
    the case this metric exists for.
    """
    seas = _mp_daily(monthly, year)
    fc = {}
    for row in (curve or []):
        v, d = row.get("mcm"), row.get("day")
        if v and d:
            fc[d] = max(0.0, v + bias * (row.get("ci") or 0.0)) * GWH_PER_MCM

    def rate(day_iso):
        r = fc.get(day_iso)
        if r is not None:
            return r
        return seas(day_iso) if seas else None

    return rate


def _uk_rundown(uk, curve=None):
    """GB days of cover as a run-down, with the range the published confidence interval implies.

    Returns None when the monthly history is incomplete, so the caller keeps the flat figure
    rather than printing a number built on a guessed month.
    """
    monthly = uk.get("avg_use_monthly")
    st = uk.get("stock_gwh")
    if not st or not monthly or not all(monthly):
        return None
    today = _gas_day_today()
    yr = int(today[:4])
    # how far the published forecast reaches, counting CONSECUTIVE gas days from today only: a
    # gap in the vintages must not be papered over with a day from the far side of it
    have = {r.get("day") for r in (curve or []) if r.get("mcm")}
    span, d = 0, today
    while d in have:
        span += 1
        d = _add_days(d, 1)
    mid = _uk_rate(monthly, curve, yr, 0.0)
    days, empty, capped = _days_rundown(st, mid, today)
    if days is None:
        return None
    ln = (uk.get("lng") or {}).get("stock_gwh") or 0
    out = {"days": days, "empty_day": empty, "capped": capped,
           "forecast_span": span, "forecast_days": round(min(days, span), 1),
           "months_held": uk.get("avg_use_months_held"),
           "basis": (f"published NTS demand forecast, {span} day{'' if span == 1 else 's'}"
                     + (", then the seasonal curve from monthly NTS history" if days > span else "")
                     if span else "seasonal demand curve from monthly NTS history")}
    if ln:
        t, te, _tc = _days_rundown(st + ln, mid, today)
        lg, _le, _lc = _days_rundown(ln, mid, today)
        out["total_days"], out["total_empty_day"] = t, te
        out["lng_days"] = lg
    if span:
        # more demand -> fewer days, so the COLD bias gives the LOW end of the range. Both the
        # storage figure and the storage+LNG total get one, because the headline on the page is
        # the total and a range under a point figure would read as a mismatch.
        cold = _uk_rate(monthly, curve, yr, 1.0)
        mild = _uk_rate(monthly, curve, yr, -1.0)
        low, _e1, _c1 = _days_rundown(st, cold, today)
        high, _e2, _c2 = _days_rundown(st, mild, today)
        if low is not None and high is not None:
            out["days_low"], out["days_high"] = low, high
        if ln:
            tl, tle, _c3 = _days_rundown(st + ln, cold, today)
            th, _e4, _c4 = _days_rundown(st + ln, mild, today)
            if tl is not None and th is not None:
                out["total_days_low"], out["total_days_high"] = tl, th
                out["total_empty_day_low"] = tle
        used = [r for r in (curve or []) if r.get("day") in have and r.get("day") < _add_days(today, span)]
        cis = [r.get("ci") for r in used if r.get("ci")]
        out["ci_mcm"] = round(sum(cis) / len(cis), 2) if cis else None
        out["ci_est"] = any(r.get("ci_est") for r in used)
        out["ci_note"] = ("National Gas's own forecast confidence interval, applied to every "
                          "forecast day together")
    return out


def get_gas_storage(demand_mcm_d=None, demand_basis=None, demand_day=None, demand_curve=None):
    """Last built payload, plus GB days of cover.

    `demand_curve` is gas_probe's forward NTS demand curve (`signals.demand_curve`): one row per
    gas day at the freshest published vintage. Given it, days of cover is a day-by-day RUN-DOWN
    along that curve instead of a division by one day's demand — which assumed every remaining
    day was like that one (Andy, 29 Nov). `demand_mcm_d` is still used for the headline sentence
    naming the day's forecast total, and for the flat figures kept beside the run-down.
    """
    _kick()
    p = dict(_payload)
    if p.get("status") == "building" and _last_error:
        p["error"] = _last_error
    uk = p.get("uk")
    if uk:
        rd = _uk_rundown(uk, demand_curve)
        if rd:
            uk = dict(uk, rundown=rd)
            p["uk"] = uk
    if uk and demand_mcm_d:
        dem = demand_mcm_d * GWH_PER_MCM            # GWh/d
        st = uk["stock_gwh"]
        ln = (uk.get("lng") or {}).get("stock_gwh") or 0
        rd = uk.get("rundown") or {}
        # What the divisor actually IS matters as much as its size. Until 261129.3 the caller
        # passed National Gas's latest instantaneous flowRate, which is quoted in mcm/d but is a
        # RATE, not a day's demand: it swings with the morning and evening peaks, so this answered
        # "how long at the rate this minute" while the label said "at today's demand" (Andy,
        # 29 Nov). The caller now passes the gas day's forecast TOTAL where it has one, and says
        # which day it is for — PUBOB623 is published D+1 from about 13:10, so from the afternoon
        # the latest forecast is TOMORROW's, and the page must say so rather than call it today's.
        dog = {"demand_mcm_d": round(demand_mcm_d, 1),
               "basis": demand_basis or "rate",
               "day": demand_day,
               "when": ("today" if demand_day == _gas_day_today()
                        else "tomorrow" if demand_day and demand_day > _gas_day_today()
                        else "that day" if demand_day else None),
               "storage_share_of_demand": round(uk["deliv_mcm_d"] / demand_mcm_d, 2),
               # the flat figures the run-down replaces, kept so the two can be compared
               "storage_days_flat": round(st / dem, 1),
               "lng_days_flat": round(ln / dem, 1),
               "total_days_flat": round((st + ln) / dem, 1)}
        if rd.get("days") is not None:
            dog.update({"method": "rundown",
                        "storage_days": rd["days"],
                        "lng_days": rd.get("lng_days", round(ln / dem, 1)),
                        "total_days": rd.get("total_days", rd["days"]),
                        "total_days_low": rd.get("total_days_low"),
                        "total_days_high": rd.get("total_days_high"),
                        "empty_day": rd.get("empty_day"),
                        "total_empty_day": rd.get("total_empty_day"),
                        "days_low": rd.get("days_low"), "days_high": rd.get("days_high"),
                        "forecast_span": rd.get("forecast_span"),
                        "forecast_days": rd.get("forecast_days"),
                        "rundown_basis": rd.get("basis"),
                        "ci_mcm": rd.get("ci_mcm"), "ci_est": rd.get("ci_est"),
                        "capped": rd.get("capped")})
        else:
            dog.update({"method": "flat",
                        "storage_days": round(st / dem, 1),
                        "lng_days": round(ln / dem, 1),
                        "total_days": round((st + ln) / dem, 1)})
        p = dict(p, days_of_gas=dog)
    return p


def gie_key_status():
    k = _load().get("key") or {}
    has = bool(_gie_key())
    return {"has_key": has, "status": (k.get("status") if has else None) or ("untested" if has else None),
            "checked": k.get("checked") if has else None}


def save_gie_key(key):
    """Save (or clear) the GIE key. Tests it with one small request first; a refused key is
    still saved so it can be corrected, and reported as rejected."""
    # Not under _lock: a background refresh can hold it for tens of seconds and the key
    # window should answer within a few. The refresher saves the store on its next pass.
    key = (key or "").strip()
    keys = _load_keys()
    _load()
    if not key:
        keys.pop("GIE", None)
        _save_keys(keys)
        _store["key"] = {"status": None, "checked": None}
        _store["gie"]["status"] = "no_key"
        _build()
        return {"ok": True, "has_key": False, "status": None}
    status = "untested"
    try:
        _gie({"type": "eu", "size": 1}, key, one_page=True, timeout=15)
        status = "ok"
    except GieKeyError:
        status = "bad_key"
    except Exception:
        status = "untested"            # GIE slow or unreachable: keep the key, checked on the next fetch
    keys["GIE"] = key
    _save_keys(keys)
    _store["key"] = {"status": status, "checked": _iso(time.time())}
    if status == "ok":
        _store["gie"]["t"] = 0         # fetch now
    _build()
    _wake.set()
    return {"ok": True, "has_key": True, "status": status}


if __name__ == "__main__":     # manual run: one refresh, print a summary
    import sys
    t0 = time.time()
    refresh_once(force="-f" in sys.argv)
    print(f"refresh {time.time() - t0:.0f} s, error: {_last_error}")
    p = get_gas_storage(demand_mcm_d=201.3)
    print(json.dumps({k: v for k, v in p.items() if k != "eu"}, indent=1, default=str)[:6000])
    eu = p.get("eu") or {}
    print("EU", eu.get("status"), eu.get("eu"))
    for c in eu.get("countries") or []:
        print(" ", c["code"], c["full"], c["ly"], c["days"], c["net_gwh_d"])
