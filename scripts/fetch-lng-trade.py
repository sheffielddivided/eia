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
     destinations, so the importers' side is the backbone.
  2. For importers that have not reported the month: exporter-reported exports
     to them ("X"), from exporters that do report (USA, Malaysia, Indonesia, ...).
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
or outlier-corrected, 3 = modelled from JODI totals).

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
JODI_FILES = 'https://api.publisher.jodidata.org/web/files/gas'
JODI_DL = 'https://www.jodidata.org/jodi-publisher/gas/{pub}/{file}'
# Unit conversion to kt LNG: KTONS as is, TJ (GCV) / 54.4, million m3 / 1.36
KT_PER = {'KTONS': 1.0, 'TJ': 1 / 54.4, 'M3': 1 / 1.36}
# Calibration: JODI totals are scaled to Comtrade where both are solid
CAL_IMP = (0.8, 1.25)       # clamp for importer factors
CAL_EXP = (0.6, 1.25)       # clamp for exporter factors (caps only)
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


def model_jodi(by_month, meta, jodi, iso2to3):
    """Step 4: fill importer gaps from JODI totals (flag 3)."""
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
    # Exporter factors: reference years, corrected for importer-side coverage
    k_exp = {}
    for (fl, c), series in J.items():
        if fl != 'EXPLNG':
            continue
        ms = [m for m in keys if m < '2025' and m in series and series[m] > 0]
        if len(ms) >= 12:
            k_exp[c] = clamp(sum(exp[m].get(c, 0) for m in ms)
                             / sum(series[m] for m in ms) / COV_REF, CAL_EXP)

    for j, m in enumerate(keys):
        flows = by_month[m]
        need = {}
        for (fl, c), series in J.items():
            if fl == 'IMPLNG' and m in series:
                g = series[m] * k_imp.get(c, 1.0) - imp[m].get(c, 0.0)
                if g > max(2e7, 0.05 * series[m]):
                    need[c] = g
        if not need:
            continue
        caps = {}
        for (fl, c), series in J.items():
            if fl == 'EXPLNG' and m in series:
                caps[c] = max(0.0, series[m] * k_exp.get(c, 1.0) - exp[m].get(c, 0.0))
        # Seed: each importer's origin mix over the 12 months up to m
        # (own reports, mirror and annual data; not modelled flows)
        world = {}
        for (e, i), (v, f) in flows.items():
            if e != 'UNK':
                world[e] = world.get(e, 0.0) + v
        seed = {}
        for c in need:
            mix = {}
            for mm in keys[max(0, j - 11):j + 1]:
                for (e, i), (v, f) in by_month[mm].items():
                    if i == c and e != 'UNK' and f != 3:
                        mix[e] = mix.get(e, 0.0) + v
            mix = mix or world
            t = sum(mix.values())
            seed[c] = {e: v / t for e, v in mix.items()} if t else {'UNK': 1.0}
        added = 0.0
        for (e, i), v in balance(need, seed, caps).items():
            ov, of = flows.get((e, i), (0.0, 3))
            flows[(e, i)] = (ov + v, 3 if ov == 0 else max(of, 1))
            added += v
        meta[m]['modelledKt'] = round(added / 1e6)
    return k_imp, k_exp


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
    July 2024). Scaled flows are flagged as estimates (2)."""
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
                        fl[k] = (v * f_scale, 2)


def build(raw, jodi=None):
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

    months = [p for p in ym_list() if p in raw.get('M', {})]
    flows_out, meta, by_month = {}, {}, {}
    for p in months:
        # Unit value fallback for rows without weight
        uv = sorted(r[3] / r[2] for r in raw['M'][p] if r[2] and r[3] and r[1] != 0)
        med = uv[len(uv) // 2] if uv else None
        reported = {r[0] for r in raw['M'][p]}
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
            if par == 0 or rep == 97 or (par, rep) in PIPE_PAIRS or par == rep:
                continue
            if kg is None and med and usd:
                kg = usd / med
            add(node(par, 'exp'), node(rep, 'imp'), kg, 0)

        mirrored = set()
        for rep, par, kg, usd in raw.get('X', {}).get(p, []):
            if rep not in EXPORTERS or par == 0 or par in reported or (rep, par) in PIPE_PAIRS:
                continue
            imp = node(par, 'imp')
            add(EXPORTERS[rep], imp, kg, 1)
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
    if jodi:
        iso2to3 = {v[2]: v[0] for v in ref.values() if v[2] and v[0]}
        iso2to3['TW'] = 'TWN'
        k_imp, k_exp = model_jodi(by_month, meta, jodi, iso2to3)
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
        lst = sorted(([e, i, round(v / 1e6, 1), f] for (e, i), (v, f) in flows.items()
                      if v >= 5e4), key=lambda x: -x[2])
        if not lst:
            meta.pop(key, None)
            continue
        flows_out[key] = lst
        for e, i, *_ in lst:
            names.setdefault(e, None)
            names.setdefault(i, None)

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
    }


def main():
    raw = json.loads(RAW.read_text()) if RAW.exists() else {}
    print('Comtrade API:', 'keyed' if KEY else 'public preview (no key)')
    if '--build-only' not in sys.argv:
        update_raw(raw)
        save_raw(raw)
    jodi = json.loads(JODI_RAW.read_text()) if JODI_RAW.exists() else None
    if '--build-only' not in sys.argv:
        try:
            jodi = fetch_jodi()
            JODI_RAW.write_text(json.dumps(jodi, separators=(',', ':')))
        except Exception as e:
            print(f'  FAILED JODI (using cache): {e}', file=sys.stderr)
    out = build(raw, jodi)
    OUT.write_text(json.dumps(out, separators=(',', ':'), ensure_ascii=False))
    last = out['months'][-1] if out['months'] else None
    print(f'Wrote {OUT} ({len(out["months"])} months, last {last})')


if __name__ == '__main__':
    main()
