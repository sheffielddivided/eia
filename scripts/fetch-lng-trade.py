#!/usr/bin/env python3
"""Fetch monthly world LNG trade by exporter and importer from UN Comtrade and
write data/lng/trade.json for lng.html.

Source: UN Comtrade, HS 271111 (natural gas, liquefied), monthly, net weight.

With COMTRADE_PRIMARY (and optionally COMTRADE_SECONDARY) set, the keyed API is used (/data/v1/get, 12 months per
call). Without it, the public preview API is used (one month per call, max 500
rows, slower). Raw rows are cached in data/lng/comtrade_raw.json; the last
REFRESH_MONTHS months are refetched each run (late reporters and revisions),
older months only if missing.

How flows are put together, per month:
  1. Importer-reported imports by origin ("M"). Most big LNG exporters (Qatar,
     Russia, Algeria, ...) report nothing, and Australia/Oman hide their
     destinations, so the importers' side is the backbone. For EU members,
     Eurostat Comext (same customs data, published ~1 month earlier) replaces
     Comtrade in months where Comext has the member's data.
  2. For importers that have not reported the month: exporter-reported exports
     to them ("X"), from exporters that do report (USA, Malaysia, Indonesia, ...).
     Comtrade's export weights are badly off for some exporters (USA ~0.6x,
     Trinidad, Nigeria), so each exporter's rows are scaled to its JODI total
     for the month when the ratio is 1.1-2.5, and not used when above 2.5.
  3. For importers that only report annually (China from 2025, Kuwait, ...):
     the annual import by origin / 12, for origins not already covered by 2.
     Only within a year that has annual data; nothing is projected forward.
  4. JODI-Gas monthly LNG totals per country (imports IMPLNG, exports EXPLNG)
     as control totals: where an importer's JODI total exceeds what steps 1-3
     found, the gap is spread over origins by the importer's recent origin mix,
     capped by each exporter's JODI total minus what is already assigned to it
     (matrix balancing). Exporters without JODI data (Russia, Oman, PNG, ...)
     are uncapped; what cannot be placed goes to 'UNK'. Exporter totals are
     only used as caps, never to add volume.
Each flow carries a flag (0 = importer, 1 = exporter mirror, 2 = annual / 12
3 = modelled from JODI totals).

Checks (see check_health): the run fails, without overwriting trade.json,
when many Comtrade calls fail, when older months change more than expected,
or when annual totals fall outside a plausible range. Warnings (stale sources,
possible new LNG producers among unlisted origins) go to data/lng/health.json
and the GitHub job summary. LNG_FORCE=1 overrides the checks.

Cleaning:
  - Origins outside EXPORTERS (countries with liquefaction plants) are not
    LNG producers: re-exports from import terminals (Belgium, Spain, Singapore,
    ...) are dropped, since the first buyer already counts the cargo as an
    import. Confidential/unspecified origins ('Areas, nes') go to 'UNK'.
  - Landlocked importers are dropped (truck LNG or pipeline gas misreported).
  - PIPE_PAIRS: pipeline gas known to be booked as LNG, dropped.
"""
import csv
import io
import json
import os
import zipfile
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path

# Primary/secondary subscription keys; switch to the next on 401/403/quota.
KEYS = [k for k in (os.environ.get(n, '').strip() for n in
        ('COMTRADE_PRIMARY', 'COMTRADE_SECONDARY', 'COMTRADE_API_KEY')) if k]
KEY = KEYS[0] if KEYS else ''
BASE = 'https://comtradeapi.un.org'
HS = '271111'
START = (2022, 1)
REFRESH_MONTHS = 18
PREVIEW_LIMIT = 500

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / 'data' / 'lng' / 'comtrade_raw.json'
OUT = ROOT / 'data' / 'lng' / 'trade.json'
JODI_RAW = ROOT / 'data' / 'lng' / 'jodi_raw.json'
COMEXT_RAW = ROOT / 'data' / 'lng' / 'comext_raw.json'
HEALTH = ROOT / 'data' / 'lng' / 'health.json'
EI_BENCH = ROOT / 'data' / 'lng' / 'benchmark_ei.json'     # scripts/parse-ei-lng-matrix.py
REVISIONS = ROOT / 'data' / 'lng' / 'revisions.json'
REV_MONTHS = 18       # months tracked in each snapshot
REV_KEEP = 156        # snapshots kept (about three years of weekly runs)
COMEXT = 'https://ec.europa.eu/eurostat/api/comext/dissemination/statistics/1.0/data/DS-045409'
EU27_ISO2 = {'AT', 'BE', 'BG', 'CY', 'CZ', 'DE', 'DK', 'EE', 'ES', 'FI', 'FR', 'GR', 'HR',
             'HU', 'IE', 'IT', 'LT', 'LU', 'LV', 'MT', 'NL', 'PL', 'PT', 'RO', 'SE', 'SI', 'SK'}
MIRROR_SCALE = (1.1, 2.5)   # scale exporter rows to JODI within this ratio range
LOG = {'errors': [], 'warnings': [], 'sources': {}}
JODI_FILES = 'https://api.publisher.jodidata.org/web/files/gas'
JODI_DL = 'https://www.jodidata.org/jodi-publisher/gas/{pub}/{file}'
# Unit conversion to kt LNG: KTONS as is, TJ (GCV) / 54.4, million m3 / 1.36
KT_PER = {'KTONS': 1.0, 'TJ': 1 / 54.4, 'M3': 1 / 1.36}
# Calibration: JODI totals are scaled to Comtrade where both are solid
CAL_IMP = (0.8, 1.25)       # clamp for importer factors
CAL_EXP = (0.6, 1.25)       # clamp for exporter factors (caps only)
BCM_PER_MT = 1.36
COV_REF = 0.85              # share of an exporter's cargoes the importer side
                            # catches in reference years (2022-2024)

# Countries with LNG liquefaction (export) capacity, M49 codes.
EXPORTERS = {
    634: 'QAT', 36: 'AUS', 842: 'USA', 643: 'RUS', 458: 'MYS', 566: 'NGA',
    360: 'IDN', 12: 'DZA', 512: 'OMN', 598: 'PNG', 780: 'TTO', 96: 'BRN',
    784: 'ARE', 579: 'NOR', 818: 'EGY', 24: 'AGO', 604: 'PER', 120: 'CMR',
    226: 'GNQ', 508: 'MOZ', 124: 'CAN', 484: 'MEX', 686: 'SEN', 478: 'MRT',
    178: 'COG', 32: 'ARG', 266: 'GAB', 434: 'LBY', 887: 'YEM',
}
# Landlocked countries: cannot receive seaborne LNG directly.
LANDLOCKED = {
    4, 31, 40, 51, 72, 108, 112, 140, 148, 203, 231, 348, 398, 417, 418, 426,
    438, 442, 454, 466, 496, 498, 562, 600, 646, 688, 703, 716, 728, 748, 757,
    762, 795, 800, 807, 854, 860, 894, 68,
}
# Pipeline gas booked under HS 271111 (exporter, importer).
PIPE_PAIRS = {(376, 818), (376, 400), (508, 710), (12, 788), (842, 484)}
# Comtrade partner codes that are not countries.
UNKNOWN = {0, 97, 290, 471, 472, 473, 492, 527, 568, 577, 636, 637, 697, 838,
           839, 849, 879, 899}
TAIWAN = 490   # 'Other Asia, nes' is Taiwan in Comtrade


def ym_list():
    today = date.today()
    y, m = START
    out = []
    while (y, m) < (today.year, today.month):
        out.append(f'{y}{m:02d}')
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def get(path, params, attempt=0):
    global KEY
    url = f'{BASE}{path}?{urllib.parse.urlencode(params)}'
    headers = {'User-Agent': 'lng-trade-fetch/1.0', 'Accept': 'application/json'}
    if KEY:
        headers['Ocp-Apim-Subscription-Key'] = KEY
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers),
                                    timeout=180) as r:
            js = json.loads(r.read())
    except urllib.error.HTTPError as e:
        if e.code in (401, 403) and KEY and KEYS.index(KEY) + 1 < len(KEYS):
            KEY = KEYS[KEYS.index(KEY) + 1]
            print(f'  HTTP {e.code}: switching to next API key', file=sys.stderr)
            return get(path, params, attempt)
        if attempt < 6:
            wait = 4 * 2 ** min(attempt, 4)
            print(f'  retry {attempt + 1} after {wait}s: {e}', file=sys.stderr)
            time.sleep(wait)
            return get(path, params, attempt + 1)
        raise
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
        if attempt < 6:
            wait = 4 * 2 ** min(attempt, 4)
            print(f'  retry {attempt + 1} after {wait}s: {e}', file=sys.stderr)
            time.sleep(wait)
            return get(path, params, attempt + 1)
        raise
    if 'data' not in js:   # 429 'Rate limit is exceeded' comes back as JSON
        if attempt < 6:
            time.sleep(3 + 3 * attempt)
            return get(path, params, attempt + 1)
        raise RuntimeError(f'{url}: {js}')
    time.sleep(1.2 if KEY else 2.2)
    return js['data']


def kg_of(r):
    if r.get('netWgt'):
        return r['netWgt']
    if r.get('qtyUnitCode') == 8 and r.get('qty'):
        return r['qty']
    if r.get('altQtyUnitCode') == 8 and r.get('altQty'):
        return r['altQty']
    return None


def compact(rows):
    """Keep total rows (no mode/customs breakdown): [reporter, partner, kg, usd]."""
    out = []
    for r in rows:
        if r.get('partner2Code', 0) != 0 or r.get('motCode', 0) != 0 \
                or r.get('customsCode', 'C00') != 'C00':
            continue
        kg = kg_of(r)
        out.append([r['reporterCode'], r['partnerCode'],
                    round(kg) if kg else None, round(r.get('primaryValue') or 0)])
    return out


def query(freq, flow, periods, reporters=None, partner=None):
    params = {'cmdCode': HS, 'flowCode': flow, 'period': ','.join(periods),
              'partner2Code': '0', 'motCode': '0', 'customsCode': 'C00',
              'includeDesc': 'false'}
    if reporters:
        params['reporterCode'] = ','.join(map(str, reporters))
    if partner is not None:
        params['partnerCode'] = str(partner)
    if KEY:
        return get(f'/data/v1/get/C/{freq}/HS', params)
    rows = get(f'/public/v1/preview/C/{freq}/HS', params)
    if len(rows) >= PREVIEW_LIMIT:
        if reporters and len(reporters) == 1:
            raise RuntimeError(f'preview truncated for single reporter {reporters}')
        # Split by reporter
        avail = reporters or sorted({r['reporterCode'] for r in get(
            f'/public/v1/preview/C/{freq}/HS', {**params, 'partnerCode': '0'})})
        half = max(1, len(avail) // 2)
        print(f'    truncated, splitting {len(avail)} reporters')
        return (query(freq, flow, periods, avail[:half], partner)
                + query(freq, flow, periods, avail[half:], partner))
    return rows


def group_by_period(rows):
    out = {}
    for r in rows:
        out.setdefault(str(r['period']), []).append(r)
    return out


def save_raw(raw):
    RAW.parent.mkdir(parents=True, exist_ok=True)
    RAW.write_text(json.dumps(raw, separators=(',', ':')))


def update_raw(raw):
    months = ym_list()
    recent = set(months[-REFRESH_MONTHS:])
    for flow in ('M', 'X'):
        store = raw.setdefault(flow, {})
        todo = [p for p in months if p in recent or p not in store]
        step = 12 if KEY else 1
        for i in range(0, len(todo), step):
            chunk = todo[i:i + step]
            print(f'[{flow}] {chunk[0]}..{chunk[-1]}', flush=True)
            try:
                rows = query('M', flow, chunk)
            except Exception as e:
                print(f'  FAILED {chunk}: {e}', file=sys.stderr)
                LOG['errors'].append(f'Comtrade {flow} {chunk[0]}..{chunk[-1]}: {e}')
                continue
            byp = group_by_period(rows)
            for p in chunk:
                store[p] = compact(byp.get(p, []))
        save_raw(raw)

    # Annual imports by origin, for importers missing months in a year.
    ann = raw.setdefault('A', {})
    years = sorted({p[:4] for p in months if p[:4] < str(date.today().year)})
    for y in years:
        ydata = ann.setdefault(y, {})
        refresh = int(y) >= date.today().year - 2
        if refresh or 'reporters' not in ydata:
            try:
                tot = query('A', 'M', [y], partner=0)
            except Exception as e:
                print(f'  FAILED annual {y}: {e}', file=sys.stderr)
                LOG['errors'].append(f'Comtrade annual {y}: {e}')
                continue
            # Only importers of some size (>= 0.1 Mt/yr) are worth a call each
            ydata['reporters'] = sorted({r['reporterCode'] for r in tot
                                         if (kg_of(r) or 0) >= 1e8})
        monthly = {}
        for p in [p for p in months if p.startswith(y)]:
            for r in raw['M'].get(p, []):
                monthly.setdefault(r[0], set()).add(p)
        nmonths = len([p for p in months if p.startswith(y)])
        by = ydata.setdefault('by', {})
        for rep in ydata['reporters']:
            if rep in LANDLOCKED or rep == 97 or len(monthly.get(rep, ())) >= nmonths:
                continue
            if str(rep) in by and not refresh:
                continue
            print(f'[A] {y} reporter {rep}', flush=True)
            try:
                by[str(rep)] = compact(query('A', 'M', [y], reporters=[rep]))
            except Exception as e:
                print(f'  FAILED annual {y} {rep}: {e}', file=sys.stderr)
                LOG['errors'].append(f'Comtrade annual {y} reporter {rep}: {e}')


def http_bytes(url, attempt=0):
    req = urllib.request.Request(url, headers={'User-Agent': 'lng-trade-fetch/1.0'})
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            return r.read()
    except (urllib.error.URLError, TimeoutError) as e:
        if attempt < 4:
            time.sleep(5 * 2 ** attempt)
            return http_bytes(url, attempt + 1)
        raise


def fetch_jodi():
    """JODI-Gas world CSV -> {iso2: {IMPLNG|EXPLNG: {YYYY-MM: {unit: value}}}}."""
    meta = json.loads(http_bytes(JODI_FILES))
    f = next(x for x in meta['files'] if x.get('format') == 'CSV')
    data = http_bytes(JODI_DL.format(pub=meta['publicationId'], file=f['filename']))
    zf = zipfile.ZipFile(io.BytesIO(data))
    name = next(n for n in zf.namelist() if n.lower().endswith('.csv'))
    start = f'{START[0]}-{START[1]:02d}'
    out = {}
    with zf.open(name) as fh:
        for r in csv.DictReader(io.TextIOWrapper(fh, encoding='utf-8-sig')):
            if r['FLOW_BREAKDOWN'] not in ('IMPLNG', 'EXPLNG') or r['TIME_PERIOD'] < start \
                    or r['UNIT_MEASURE'] not in KT_PER:
                continue
            try:
                v = float(r['OBS_VALUE'])
            except ValueError:
                continue
            out.setdefault(r['REF_AREA'], {}).setdefault(r['FLOW_BREAKDOWN'], {}) \
                .setdefault(r['TIME_PERIOD'], {})[r['UNIT_MEASURE']] = v
    print(f'[JODI] publication {meta["publicationId"]}: {len(out)} countries')
    return out


def fetch_comext(cache):
    """EU members' LNG imports by origin from Eurostat Comext (kg), cached as
    {YYYYMM: [[reporter_iso2, partner_iso2, kg], ...]}."""
    from eurostat_common import records
    months = ym_list()
    recent = set(months[-REFRESH_MONTHS:])
    todo = [p for p in months if p in recent or p not in cache]
    for i in range(0, len(todo), 6):
        chunk = todo[i:i + 6]
        q = [('format', 'JSON'), ('lang', 'en'), ('freq', 'M'), ('product', HS),
             ('flow', '1'), ('indicators', 'QUANTITY_IN_100KG')]
        q += [('time', f'{p[:4]}-{p[4:]}') for p in chunk]
        print(f'[Comext] {chunk[0]}..{chunk[-1]}', flush=True)
        js = json.loads(http_bytes(f'{COMEXT}?{urllib.parse.urlencode(q)}'))
        rows = {}
        for co, v in records(js):
            r, pa = co['reporter'], co['partner']
            if r not in EU27_ISO2 or len(pa) != 2 or v <= 0:
                continue
            rows.setdefault(co['time'].replace('-', ''), []).append([r, pa, round(v * 100)])
        for p in chunk:
            if rows.get(p):
                cache[p] = rows[p]
    return cache


def jodi_kg(units):
    for u in ('KTONS', 'TJ', 'M3'):      # mass first, then energy, then volume
        if u in units:
            return units[u] * KT_PER[u] * 1e6
    return None


def balance(need, seed, caps, iters=60):
    """Spread each importer's gap need[i] over origins by seed[i] (shares),
    keeping each capped origin's column sum <= caps[e]. Returns {(e, i): kg}."""
    A = {i: {e: need[i] * w for e, w in seed[i].items()} for i in need}
    for _ in range(iters):
        col = {}
        for i in A:
            for e, v in A[i].items():
                col[e] = col.get(e, 0.0) + v
        for e, s in col.items():
            c = caps.get(e)
            if c is not None and s > c * 1.0001:
                f = c / s if s else 0.0
                for i in A:
                    if e in A[i]:
                        A[i][e] *= f
                col[e] = c
        done = True
        for i in A:
            d = need[i] - sum(A[i].values())
            if d <= need[i] * 1e-4:
                continue
            done = False
            free = {e: w for e, w in seed[i].items()
                    if caps.get(e) is None or col.get(e, 0.0) < caps[e] * 0.9999}
            if not free:
                A[i]['UNK'] = A[i].get('UNK', 0.0) + d
                continue
            tw = sum(free.values())
            for e, w in free.items():
                A[i][e] = A[i].get(e, 0.0) + d * w / tw
        if done:
            break
    return {(e, i): v for i in A for e, v in A[i].items() if v > 0}


def model_jodi(by_month, meta, jodi, iso2to3, ei=None):
    """Step 4: fill importer gaps from JODI totals. Returns the modelled
    additions per month, {m: {(e, i): kg}}, kept apart from the reported
    flows so they can be shown separately (flag 3)."""
    mod = {}
    J = {}
    for c2, flows in jodi.items():
        c3 = iso2to3.get(c2)
        if not c3:
            continue
        for fl, series in flows.items():
            for per, units in series.items():
                kg = jodi_kg(units)
                if kg is not None:
                    J.setdefault((fl, c3), {})[per] = kg
    keys = list(by_month)

    # Importers known only from annual data (/12, flag 2): give the year the
    # monthly shape of their JODI imports, keeping the Comtrade annual level.
    # (A flat /12 plus top-ups in high months only would overshoot the year.)
    shaped = set()
    for (fl, c), series in J.items():
        if fl != 'IMPLNG':
            continue
        for y in sorted({m[:4] for m in keys}):
            ms = [m for m in keys if m[:4] == y and any(
                i == c and f == 2 for (e, i), (v, f) in by_month[m].items())]
            if not ms or any(m not in series for m in ms) or not sum(series[m] for m in ms):
                continue
            f2 = {m: sum(v for (e, i), (v, f) in by_month[m].items() if i == c and f == 2) for m in ms}
            f1 = {m: sum(v for (e, i), (v, f) in by_month[m].items() if i == c and f == 1) for m in ms}
            level = sum(f2.values()) + sum(f1.values())
            jy = sum(series[m] for m in ms)
            for m in ms:
                target = level * series[m] / jy
                k = max(0.0, target - f1[m]) / f2[m] if f2[m] else 1.0
                fl_m = by_month[m]
                for key, (v, f) in list(fl_m.items()):
                    if key[1] == c and f == 2:
                        fl_m[key] = (v * k, 2)
                shaped.add((c, m))

    imp = {m: {} for m in keys}
    self_rep = {m: {} for m in keys}
    exp = {m: {} for m in keys}
    for m, flows in by_month.items():
        for (e, i), (v, f) in flows.items():
            imp[m][i] = imp[m].get(i, 0.0) + v
            exp[m][e] = exp[m].get(e, 0.0) + v
            if f == 0:
                self_rep[m][i] = self_rep[m].get(i, 0.0) + v

    def clamp(x, lo_hi):
        return min(max(x, lo_hi[0]), lo_hi[1])

    # Importer factors: months where the importer reported itself (last 24)
    k_imp = {}
    for (fl, c), series in J.items():
        if fl != 'IMPLNG':
            continue
        ms = [m for m in keys if m in series and series[m] > 0
              and self_rep[m].get(c, 0) >= 0.9 * imp[m].get(c, 1e-9)][-24:]
        if len(ms) >= 6:
            k_imp[c] = clamp(sum(imp[m][c] for m in ms) / sum(series[m] for m in ms), CAL_IMP)
    # Exporter factors: against the Energy Institute's annual LNG exports for
    # full years before the benchmark year (so that year stays independent);
    # otherwise against what importers report, corrected for coverage.
    k_exp = {}
    ei_exp = (ei or {}).get('exportsByYear', {})
    ei_year = (ei or {}).get('year', 0)
    for (fl, c), series in J.items():
        if fl != 'EXPLNG':
            continue
        ys = [y for y in sorted({m[:4] for m in keys}) if int(y) < ei_year
              and ei_exp.get(c, {}).get(y) and all(f'{y}-{mm:02d}' in series for mm in range(1, 13))]
        if ys:
            ei_kg = sum(ei_exp[c][y] / BCM_PER_MT * 1e9 for y in ys)
            j_kg = sum(series[f'{y}-{mm:02d}'] for y in ys for mm in range(1, 13))
            if j_kg:
                k_exp[c] = clamp(ei_kg / j_kg, CAL_EXP)
                continue
        ms = [m for m in keys if m < '2025' and m in series and series[m] > 0]
        if len(ms) >= 12:
            k_exp[c] = clamp(sum(exp[m].get(c, 0) for m in ms)
                             / sum(series[m] for m in ms) / COV_REF, CAL_EXP)
    # Importers' origin mix per the EI matrix, for importers without own data
    ei_mix = {}
    for i, row in (ei or {}).get('imports', {}).items():
        mix = {e: v for e, v in row.items() if not e.startswith(('_', 'OTHER'))}
        t = sum(mix.values())
        if t:
            ei_mix[i] = {e: v / t for e, v in mix.items()}
    ei_seeded = set()

    for j, m in enumerate(keys):
        flows = by_month[m]
        need = {}
        for (fl, c), series in J.items():
            if fl == 'IMPLNG' and m in series and (c, m) not in shaped:
                g = series[m] * k_imp.get(c, 1.0) - imp[m].get(c, 0.0)
                if g > max(2e7, 0.05 * series[m]):
                    need[c] = g
        if not need:
            continue
        caps = {}
        for (fl, c), series in J.items():
            if fl == 'EXPLNG' and m in series:
                caps[c] = max(0.0, series[m] * k_exp.get(c, 1.0) - exp[m].get(c, 0.0))
        # Seed: each importer's origin mix from origin-complete sources only,
        # its own reports and annual data (flags 0 and 2). Mirror flows only
        # exist for exporters that report (USA, Malaysia, ...), so they would
        # under-weight Qatar, Russia, Algeria etc. Last 12 months, else the
        # whole history up to m, else this month's world mix.
        world = {}
        for (e, i), (v, f) in flows.items():
            if e != 'UNK' and f in (0, 2):
                world[e] = world.get(e, 0.0) + v
        seed = {}
        for c in need:
            mix = {}
            jimp = J.get(('IMPLNG', c), {})
            for span in (keys[max(0, j - 11):j + 1], keys[:j + 1]):
                mix = {}
                for mm in span:
                    for (e, i), (v, f) in by_month[mm].items():
                        if i == c and e != 'UNK' and f in (0, 2):
                            mix[e] = mix.get(e, 0.0) + v
                # only a mix that covers at least half of what the importer
                # took in (per JODI) over the span is representative
                jtot = sum(jimp.get(mm, 0.0) for mm in span)
                if mix and sum(mix.values()) >= 0.5 * jtot:
                    break
                mix = {}
            if not mix and c in ei_mix:
                mix = ei_mix[c]
                ei_seeded.add((c, m[:4]))
            mix = mix or world
            t = sum(mix.values())
            seed[c] = {e: v / t for e, v in mix.items()} if t else {'UNK': 1.0}
        mod[m] = balance(need, seed, caps)
        meta[m]['modelledKt'] = round(sum(mod[m].values()) / 1e6)
    return k_imp, k_exp, mod, ei_seeded


def mark_missing(by_month, meta, jodi_imp, annual_imp, min_kg=1e9, prelim_share=0.10):
    """Per month: large buyers (median >= 1 Mt/month over the 12 months before)
    with no own Comtrade report, no JODI total and no annual data. Their share
    of normal volume decides whether the month is preliminary."""
    keys = list(by_month)
    tot, own = {}, {}
    for m, flows in by_month.items():
        for (e, i), (v, f) in flows.items():
            tot.setdefault(i, {})[m] = tot.get(i, {}).get(m, 0.0) + v
            if f == 0:
                own.setdefault(i, set()).add(m)
    for j, m in enumerate(keys):
        base = keys[max(0, j - 12):j]
        if len(base) < 6:
            continue
        med, miss = {}, []
        for i, series in tot.items():
            v = sorted(series.get(k, 0.0) for k in base)
            md = v[len(v) // 2]
            if md < min_kg:
                continue
            med[i] = md
            covered = (m in own.get(i, ()) or m in jodi_imp.get(i, ())
                       or m[:4] in annual_imp.get(i, ()))
            if not covered:
                miss.append(i)
        share = sum(med[i] for i in miss) / sum(med.values()) if med else 0.0
        miss.sort(key=lambda i: -med[i])
        meta[m]['missing'] = miss
        meta[m]['missingShare'] = round(share, 3)
        meta[m]['prelim'] = share > prelim_share


def benchmark(flows_out, ei, ei_seeded):
    """Compare the benchmark year's flows with the Energy Institute matrix
    (bcm). Importers whose modelled flows used the EI mix as input are left
    out of the error figures, so the comparison stays independent."""
    if not ei:
        return None
    y = str(ei['year'])
    ms = [m for m in flows_out if m.startswith(y)]
    if len(ms) < 12:
        return None
    k = BCM_PER_MT / 1e3                     # kt -> bcm
    ex, im, pair = {}, {}, {}
    for m in ms:
        for e, i, kt, f in flows_out[m]:
            ex[e] = ex.get(e, 0) + kt * k
            im[i] = im.get(i, 0) + kt * k
            pair[(e, i)] = pair.get((e, i), 0) + kt * k
    seeded = sorted(c for c, yy in ei_seeded if yy == y)
    rnd = lambda v: round(v, 1)
    exp_rows = [[c, rnd(ex.get(c, 0)), v] for c, v in ei['exportTotals'].items()
                if not c.startswith(('_', 'OTHER'))]
    imp_rows = [[c, rnd(im.get(c, 0)), r['_total'], c in seeded] for c, r in ei['imports'].items()
                if not c.startswith(('OTHER', 'REST'))]
    pairs = sorted(([e, i, rnd(pair.get((e, i), 0)), v, i in seeded]
                    for i, r in ei['imports'].items() if not i.startswith(('OTHER', 'REST'))
                    for e, v in r.items() if not e.startswith(('_', 'OTHER'))),
                   key=lambda x: -x[3])

    def err(rows, ours, theirs, skip=None):
        rows = [r for r in rows if not (skip is not None and r[skip])]
        den = sum(r[theirs] for r in rows)
        return round(sum(abs(r[ours] - r[theirs]) for r in rows) / den * 100, 1) if den else None
    return {
        'year': int(y), 'source': ei['source'], 'unit': 'bcm',
        'world': [rnd(sum(ex.values())), ei['exportTotals']['_total']],
        'error': {'exporters': err(exp_rows, 1, 2), 'importers': err(imp_rows, 1, 2, 3),
                  'pairs': err(pairs, 2, 3, 4)},
        'eiSeeded': seeded,
        'exporters': sorted(exp_rows, key=lambda r: -r[2]),
        'importers': sorted(imp_rows, key=lambda r: -r[2]),
        'pairs': pairs[:30],
    }


def load_ref():
    url = f'{BASE}/files/v1/app/reference/partnerAreas.json'
    with urllib.request.urlopen(urllib.request.Request(
            url, headers={'User-Agent': 'lng-trade-fetch/1.0'}), timeout=120) as r:
        res = json.loads(r.read())['results']
    return {r['PartnerCode']: (r.get('PartnerCodeIsoAlpha3') or '', r['PartnerDesc'],
                               r.get('PartnerCodeIsoAlpha2') or '')
            for r in res}


def fix_outliers(by_month, window=6, ratio=2.5, min_excess=3e8):
    """Scale down an importer's month when its total is > ratio x the median of
    the surrounding months and > 2x their maximum (one-off customs bookings, e.g. the Netherlands in
    July 2024). Scaled flows keep their source flag."""
    keys = list(by_month)
    tot = {}
    for m, flows in by_month.items():
        for (e, i), (v, f) in flows.items():
            tot.setdefault(i, {}).setdefault(m, 0.0)
            tot[i][m] += v
    for i, series in tot.items():
        for j, m in enumerate(keys):
            t = series.get(m, 0.0)
            around = sorted(series[k] for k in keys[max(0, j - window):j + window + 1]
                            if k != m and series.get(k))
            # need months on both sides (no judgement at the series edges)
            if len(around) < 4 or j < 2 or j > len(keys) - 3:
                continue
            med = around[len(around) // 2]
            # also > 2x the largest month around it, so seasonal peaks (UK
            # winters) are kept
            # and > 2x the same month a year earlier (seasonal importers such
            # as Argentina, whose winter peak may lie outside the window)
            ly = series.get(f'{int(m[:4]) - 1}{m[4:]}', 0.0)
            if t > ratio * med and t > 2 * around[-1] and t > 2 * ly \
                    and t - med > min_excess:
                f_scale = med / t
                print(f'  outlier {i} {m}: {t / 1e9:.2f} Mt -> {med / 1e9:.2f} Mt')
                fl = by_month[m]
                for k, (v, f) in list(fl.items()):
                    if k[1] == i:
                        fl[k] = (v * f_scale, f)   # keep the source flag


def build(raw, jodi=None, comext=None, ei=None):
    ref = load_ref()
    iso = {c: v[0] for c, v in ref.items()}
    iso[TAIWAN] = 'TWN'
    names = {}

    def node(code, side):
        if side == 'exp':
            if code in EXPORTERS:
                return EXPORTERS[code]
            if code in UNKNOWN or not iso.get(code):
                return 'UNK'
            return 'REX'
        if code in UNKNOWN or code in LANDLOCKED or not iso.get(code):
            return None
        return iso[code]

    iso2_m49 = iso2_to_m49(ref, raw)
    # JODI export totals (kg) by M49 exporter code, for scaling mirror rows
    jexp = {}
    for c2, fl in (jodi or {}).items():
        m49 = iso2_m49.get(c2)
        if m49 in EXPORTERS:
            for per, units in fl.get('EXPLNG', {}).items():
                kg = jodi_kg(units)
                if kg:
                    jexp[(m49, per.replace('-', ''))] = kg
    comext = comext or {}
    months = [p for p in ym_list() if p in raw.get('M', {})]
    flows_out, meta, by_month = {}, {}, {}
    for p in months:
        # Unit value fallback for rows without weight
        uv = sorted(r[3] / r[2] for r in raw['M'][p] if r[2] and r[3] and r[1] != 0)
        med = uv[len(uv) // 2] if uv else None
        # EU members covered by Comext this month: use Comext instead of Comtrade
        cx_rows = [(iso2_m49.get(r), 158 if pa == 'TW' else iso2_m49.get(pa, 899), kg)
                   for r, pa, kg in comext.get(p, [])]
        cx_rep = {r for r, _, _ in cx_rows if r}
        reported = {r[0] for r in raw['M'][p]} | cx_rep
        flows = {}

        def add(e, i, kg, flag):
            # Re-exports are dropped: the cargo is already counted as an
            # import by the first buyer (e.g. US LNG via Belgium to Germany)
            if e is None or e == 'REX' or i is None or kg is None or kg <= 0:
                return
            k = (e, i)
            v, f = flows.get(k, (0.0, 0))
            flows[k] = (v + kg, max(f, flag))

        for rep, par, kg, usd in raw['M'][p]:
            if par == 0 or rep == 97 or rep in cx_rep or (par, rep) in PIPE_PAIRS or par == rep:
                continue
            if kg is None and med and usd:
                kg = usd / med
            add(node(par, 'exp'), node(rep, 'imp'), kg, 0)
        for rep, par, kg in cx_rows:
            if rep and par != rep and (par, rep) not in PIPE_PAIRS:
                add(node(par, 'exp'), node(rep, 'imp'), kg, 0)

        # Exporter-side totals in Comtrade vs JODI: scale factor per exporter
        xworld = {}
        for rep, par, kg, usd in raw.get('X', {}).get(p, []):
            if par == 0 and kg:
                xworld[rep] = kg
        xscale = {}
        for rep, w in xworld.items():
            j = jexp.get((rep, p))
            if j:
                r = j / w
                xscale[rep] = r if MIRROR_SCALE[0] <= r <= MIRROR_SCALE[1] else \
                    (None if r > MIRROR_SCALE[1] else 1.0)

        mirrored = set()
        for rep, par, kg, usd in raw.get('X', {}).get(p, []):
            if rep not in EXPORTERS or par == 0 or par in reported or (rep, par) in PIPE_PAIRS:
                continue
            sc = xscale.get(rep, 1.0)
            if sc is None or kg is None:
                continue
            imp = node(par, 'imp')
            add(EXPORTERS[rep], imp, kg * sc, 1)
            mirrored.add((rep, par))

        ann = raw.get('A', {}).get(p[:4], {}).get('by', {})
        for rep_s, rows in ann.items():
            rep = int(rep_s)
            if rep in reported:
                continue
            for _, par, kg, usd in rows:
                if par == 0 or par == rep or (par, rep) in PIPE_PAIRS or (par, rep) in mirrored:
                    continue
                add(node(par, 'exp'), node(rep, 'imp'), kg / 12 if kg else None, 2)

        key = f'{p[:4]}-{p[4:]}'
        by_month[key] = flows
        meta[key] = {'importersReporting': len([r for r in reported
                                                 if r not in LANDLOCKED and r != 97])}

    fix_outliers(by_month)
    mod, ei_seeded = {}, set()
    if jodi:
        iso2to3 = {c2: iso[c] for c2, c in iso2_m49.items() if iso.get(c)}
        iso2to3['TW'] = 'TWN'
        k_imp, k_exp, mod, ei_seeded = model_jodi(by_month, meta, jodi, iso2to3, ei)
        jodi_imp = {iso2to3[c2]: set(f.get('IMPLNG', {})) for c2, f in jodi.items()
                    if c2 in iso2to3}
        print('  JODI factors, importers:', {k: round(v, 2) for k, v in sorted(k_imp.items())})
        print('  JODI factors, exporters:', {k: round(v, 2) for k, v in sorted(k_exp.items())})
    annual_imp = {}
    for y, yd in raw.get('A', {}).items():
        for rep_s in yd.get('by', {}):
            c = iso.get(int(rep_s))
            if c:
                annual_imp.setdefault(c, set()).add(y)
    mark_missing(by_month, meta, jodi_imp if jodi else {}, annual_imp)
    for key, flows in by_month.items():
        lst = [[e, i, round(v / 1e6, 1), f] for (e, i), (v, f) in flows.items() if v >= 5e4]
        lst += [[e, i, round(v / 1e6, 1), 3] for (e, i), v in mod.get(key, {}).items() if v >= 5e4]
        lst.sort(key=lambda x: -x[2])
        if not lst:
            meta.pop(key, None)
            continue
        flows_out[key] = lst
        for e, i, *_ in lst:
            names.setdefault(e, None)
            names.setdefault(i, None)

    bench = benchmark(flows_out, ei, ei_seeded)
    code_of = {v: c for c, v in iso.items() if v}
    for k in names:
        names[k] = ref.get(code_of.get(k), ('', k))[1]
    return {
        'updatedAt': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
        'source': 'UN Comtrade, HS 271111 (LNG), monthly net weight; JODI-Gas LNG totals',
        'unit': 'kt',
        'months': list(flows_out),
        'names_en': names,
        'meta': meta,
        'flows': flows_out,
        'benchmark': bench,
    }


def iso2_to_m49(ref, raw):
    """ISO2 -> M49. Several codes can share an ISO2 (USA 840/842, India
    356/699, Belgium 56/58, ...): take the one Comtrade's data actually uses.
    Taiwan is left out (Comtrade uses 490 'Other Asia, nes')."""
    used = {}
    for store in (raw.get('M', {}), raw.get('X', {})):
        for rows in store.values():
            for r in rows:
                used[r[0]] = used.get(r[0], 0) + 1
                used[r[1]] = used.get(r[1], 0) + 1
    out = {}
    for c, v in sorted(ref.items(), key=lambda cv: used.get(cv[0], 0)):
        if v[2]:
            out[v[2]] = c           # most used code is written last
    out.pop('TW', None)
    return out


def candidate_producers(raw, months, ref, recent=6, min_kg=3e8, jodi=None):
    """Unlisted origins that look like new LNG exporters: >= 0.3 Mt to at
    least two importers over the last months, and more exported than the
    origin itself imported (so not a re-export hub)."""
    ms = [p for p in months if raw['M'].get(p)][-recent:]
    out_kg, buyers, in_kg = {}, {}, {}
    for p in ms:
        for rep, par, kg, usd in raw['M'][p]:
            if not kg or par == 0:
                continue
            in_kg[rep] = in_kg.get(rep, 0) + kg
            if par in EXPORTERS or par in UNKNOWN or par == rep or (par, rep) in PIPE_PAIRS \
                    or rep in LANDLOCKED:
                continue
            out_kg[par] = out_kg.get(par, 0) + kg
            buyers.setdefault(par, set()).add(rep)
    # The origin's own LNG imports per JODI count too (hubs such as Belgium)
    iso2 = iso2_to_m49(ref, raw)
    pers = {f'{p[:4]}-{p[4:]}' for p in ms}
    for c2, fl in (jodi or {}).items():
        c = iso2.get(c2)
        for per, units in fl.get('IMPLNG', {}).items():
            if c and per in pers:
                in_kg[c] = in_kg.get(c, 0) + (jodi_kg(units) or 0)
    return [f'{ref.get(c, ("", str(c)))[1]} ({v / 1e9:.2f} Mt to {len(buyers[c])} importers)'
            for c, v in sorted(out_kg.items(), key=lambda x: -x[1])
            if v >= min_kg and len(buyers[c]) >= 2 and in_kg.get(c, 0) < v]


def check_health(old, new):
    """Compare the new output with the committed one. Returns fatal problems."""
    fatal = []
    if len(LOG['errors']) > 3:
        fatal.append(f'{len(LOG["errors"])} failed Comtrade calls')
    if old:
        if len(new['months']) < len(old['months']):
            fatal.append(f'months dropped: {len(old["months"])} -> {len(new["months"])}')
        tot = lambda d, m: sum(f[2] for f in d['flows'].get(m, []))
        newest = new['months'][-1] if new['months'] else ''
        y, mo = int(newest[:4]), int(newest[5:])
        cut_old = f'{y - 1}-{mo:02d}'           # older than 12 months
        for m in old['months']:
            if old['meta'].get(m, {}).get('prelim') or new['meta'].get(m, {}).get('prelim'):
                continue
            a, b = tot(old, m), tot(new, m)
            if not a:
                continue
            ch = abs(b / a - 1)
            limit = 0.03 if m < cut_old else 0.15
            if ch > limit:
                fatal.append(f'{m}: total changed {a / 1e3:.1f} -> {b / 1e3:.1f} Mt '
                             f'({ch * 100:.0f} % > {limit * 100:.0f} %)')
    years = {}
    for m in new['months']:
        years.setdefault(m[:4], []).append(sum(f[2] for f in new['flows'][m]) / 1e3)
    for yv, vals in years.items():
        if len(vals) == 12 and not 300 <= sum(vals) <= 520:
            fatal.append(f'{yv}: annual total {sum(vals):.0f} Mt outside 300-520 Mt')
    return fatal


def snapshot(out):
    """Per month (last REV_MONTHS): total and the part from each source (kt),
    plus totals per exporter and importer, for the revision log."""
    snap = {}
    for m in out['months'][-REV_MONTHS:]:
        by_flag, ex, im = [0.0] * 4, {}, {}
        for e, i, kt, f in out['flows'][m]:
            by_flag[f] += kt
            ex[e] = ex.get(e, 0) + kt
            im[i] = im.get(i, 0) + kt
        top = lambda d: {k: round(v) for k, v in sorted(d.items(), key=lambda x: -x[1])[:12]}
        snap[m] = {'kt': round(sum(by_flag)), 'byFlag': [round(v) for v in by_flag],
                   'prelim': bool(out['meta'].get(m, {}).get('prelim')),
                   'exporters': top(ex), 'importers': top(im)}
    return snap


def log_revision(out):
    """Append today's snapshot to revisions.json when it differs from the last."""
    rev = json.loads(REVISIONS.read_text()) if REVISIONS.exists() else {'snapshots': []}
    snap = snapshot(out)
    last = rev['snapshots'][-1]['months'] if rev['snapshots'] else None
    if snap != last:
        rev['snapshots'].append({'date': out['updatedAt'][:10], 'months': snap})
        rev['snapshots'] = rev['snapshots'][-REV_KEEP:]
        REVISIONS.write_text(json.dumps(rev, separators=(',', ':'), ensure_ascii=False))
        print(f'Revision log: snapshot {out["updatedAt"][:10]} added '
              f'({len(rev["snapshots"])} in total)')


def main():
    raw = json.loads(RAW.read_text()) if RAW.exists() else {}
    jodi = json.loads(JODI_RAW.read_text()) if JODI_RAW.exists() else None
    comext = json.loads(COMEXT_RAW.read_text()) if COMEXT_RAW.exists() else {}
    ei = json.loads(EI_BENCH.read_text()) if EI_BENCH.exists() else None
    print('Comtrade API:', 'keyed' if KEY else 'public preview (no key)')
    if '--build-only' not in sys.argv:
        update_raw(raw)
        save_raw(raw)
        try:
            jodi = fetch_jodi()
            JODI_RAW.write_text(json.dumps(jodi, separators=(',', ':')))
        except Exception as e:
            print(f'  FAILED JODI (using cache): {e}', file=sys.stderr)
            LOG['warnings'].append(f'JODI fetch failed, using cached data: {e}')
        try:
            comext = fetch_comext(comext)
            COMEXT_RAW.write_text(json.dumps(comext, separators=(',', ':')))
        except Exception as e:
            print(f'  FAILED Comext (using cache): {e}', file=sys.stderr)
            LOG['warnings'].append(f'Comext fetch failed, using cached data: {e}')

    out = build(raw, jodi, comext, ei)

    # Source freshness
    today = date.today()
    def age(per):      # months between per (YYYYMM or YYYY-MM) and today
        per = per.replace('-', '')
        return (today.year - int(per[:4])) * 12 + today.month - int(per[4:6])
    last_ct = max((p for p, rows in raw.get('M', {}).items() if len(rows) > 100), default=None)
    last_jodi = max((per for f in (jodi or {}).values() for s in f.values() for per in s), default=None)
    last_cx = max(comext, default=None)
    for name, per, limit in (('Comtrade', last_ct, 6), ('JODI', last_jodi, 4), ('Comext', last_cx, 4)):
        LOG['sources'][name] = per
        if not per or age(per) > limit:
            LOG['warnings'].append(f'{name} looks stale: latest month {per}')
    b = out.get('benchmark')
    if b and b['error']['pairs'] and b['error']['pairs'] > 20:
        LOG['warnings'].append(f'Trade pairs deviate {b["error"]["pairs"]} % from the '
                               f'Energy Institute matrix for {b["year"]}')
    if ei and today.year - ei['year'] >= 2 and today.month >= 8:
        LOG['warnings'].append(f'Energy Institute benchmark is for {ei["year"]}: add the new '
                               'Statistical Review with scripts/parse-ei-lng-matrix.py')
    ref = load_ref()
    for c in candidate_producers(raw, sorted(raw.get('M', {})), ref, jodi=jodi):
        LOG['warnings'].append(f'Possible new LNG producer or misclassified flow: {c}')

    old = json.loads(OUT.read_text()) if OUT.exists() else None
    fatal = check_health(old, out)
    health = {'checkedAt': out['updatedAt'], 'sources': LOG['sources'],
              'errors': LOG['errors'], 'warnings': LOG['warnings'], 'fatal': fatal}
    HEALTH.write_text(json.dumps(health, indent=1, ensure_ascii=False))
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary, 'a') as fh:
            fh.write('## LNG trade data\n\n')
            fh.write(f'Sources (latest month): {LOG["sources"]}\n\n')
            for title, items in (('Fatal', fatal), ('Errors', LOG['errors']),
                                 ('Warnings', LOG['warnings'])):
                if items:
                    fh.write(f'### {title}\n' + ''.join(f'- {x}\n' for x in items) + '\n')
    for w in LOG['warnings']:
        print('WARNING:', w)
    if fatal and os.environ.get('LNG_FORCE') != '1':
        for f in fatal:
            print('FATAL:', f, file=sys.stderr)
        print('Checks failed: trade.json NOT updated (set LNG_FORCE=1 to override).',
              file=sys.stderr)
        sys.exit(1)
    out['sourcesLatest'] = LOG['sources']
    log_revision(out)
    OUT.write_text(json.dumps(out, separators=(',', ':'), ensure_ascii=False))
    last = out['months'][-1] if out['months'] else None
    print(f'Wrote {OUT} ({len(out["months"])} months, last {last})')


if __name__ == '__main__':
    main()
