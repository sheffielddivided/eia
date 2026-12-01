#!/usr/bin/env python3
"""Parse the LNG trade matrix ("Natural gas: Trade movements <year> as
liquefied natural gas") from the Energy Institute Statistical Review PDF into
data/lng/benchmark_ei.json, used by fetch-lng-trade.py to compare its annual
flows with an independent source (EI, based on GIIGNL and S&P Global).

The EI site blocks automated downloads, so this runs by hand once a year
(the Review comes out in late June):

    python3 scripts/parse-ei-lng-matrix.py <Statistical-Review.pdf> [year]

Needs pdftotext (poppler-utils). Values are billion cubic metres (EI standard:
15 C, 1013 mbar, GCV 40 MJ/m3); the matrix includes re-exports.
"""
import json
import re
import subprocess
import sys
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / 'data' / 'lng' / 'benchmark_ei.json'

# Exporter columns, left to right, as in the 2025/2026 editions
COLS = ['USA', 'PER', 'TTO', 'OTHER_AMERICAS', 'NOR', 'OTHER_EUROPE', 'RUS', 'OMN',
        'QAT', 'ARE', 'DZA', 'AGO', 'EGY', 'NGA', 'OTHER_AFRICA', 'AUS', 'BRN',
        'IDN', 'MYS', 'PNG', 'OTHER_ASIA_PACIFIC']
ROWS = {
    'Canada': 'CAN', 'Mexico': 'MEX', 'US': 'USA', 'Argentina': 'ARG', 'Brazil': 'BRA',
    'Chile': 'CHL', 'Other S. & Cent. America': 'OTHER_SC_AMERICA', 'Belgium': 'BEL',
    'France': 'FRA', 'Italy': 'ITA', 'Spain': 'ESP', 'Türkiye': 'TUR',
    'United Kingdom': 'GBR', 'Other European Union': 'OTHER_EU', 'Rest of Europe': 'REST_EUROPE',
    'Egypt': 'EGY', 'Kuwait': 'KWT', 'United Arab Emirates': 'ARE',
    'Other Middle East & Africa': 'OTHER_ME_AFRICA', 'China': 'CHN', 'India': 'IND',
    'Japan': 'JPN', 'Malaysia': 'MYS', 'Pakistan': 'PAK', 'Singapore': 'SGP',
    'South Korea': 'KOR', 'Taiwan': 'TWN', 'Thailand': 'THA',
    'Other Asia Pacific': 'OTHER_ASIA_PACIFIC',
}


# Country rows of the "LNG imports" / "LNG exports" tables (one page before
# the matrix): billion cubic metres per year, 11 years + 3 percentage columns
EXP_NAMES = {'US': 'USA', 'Peru': 'PER', 'Trinidad & Tobago': 'TTO', 'Russian Federation': 'RUS',
             'Norway': 'NOR', 'Oman': 'OMN', 'Qatar': 'QAT', 'United Arab Emirates': 'ARE',
             'Algeria': 'DZA', 'Angola': 'AGO', 'Egypt': 'EGY', 'Nigeria': 'NGA',
             'Australia': 'AUS', 'Brunei': 'BRN', 'Indonesia': 'IDN', 'Malaysia': 'MYS',
             'Papua New Guinea': 'PNG'}


def year_table(txt, nth, names):
    """nth (0 = imports, 1 = exports) year table after the 'LNG imports' title."""
    i = txt.index('Natural gas LNG imports')
    hdrs = list(re.finditer(r'Billion cubic metres((?: \d{4})+)', txt[i:]))
    hdr = hdrs[nth]
    years = []
    for y in hdr.group(1).split():        # header ends with share/growth years
        if years and int(y) <= int(years[-1]):
            break
        years.append(y)
    block = txt[i + hdr.end():]
    end = re.search(r'\nTotal (LNG exports|World)', block)
    block = block[:end.start()] if end else block[:6000]
    out = {}
    for line in block.splitlines():
        for name, code in sorted(names.items(), key=lambda x: -len(x[0])):
            if line.startswith(name + ' '):
                toks = line[len(name):].split()[:len(years)]
                if len(toks) == len(years):
                    out[code] = {y: num(t) for y, t in zip(years, toks)}
                break
    return out


def num(tok):
    if tok in ('–', '-'):
        return 0.0
    if tok == '^':
        return 0.02          # "less than 0.05"
    return float(tok)


def main():
    pdf = sys.argv[1]
    year = sys.argv[2] if len(sys.argv) > 2 else None
    txt = subprocess.run(['pdftotext', '-raw', pdf, '-'], capture_output=True,
                         text=True, check=True).stdout
    m = re.search(r'Trade movements (\d{4}) as liquefied natural gas', txt)
    if not m:
        sys.exit('LNG trade matrix not found in the PDF')
    year = year or m.group(1)
    block = txt[m.end():]
    block = block[:block.index('Total exports') + 400]
    flows, totals = {}, None
    for line in block.splitlines():
        for name, code in sorted(ROWS.items(), key=lambda x: -len(x[0])):
            if line.startswith(name + ' '):
                toks = line[len(name):].split()
                if len(toks) == len(COLS) + 1:
                    flows[code] = {c: num(t) for c, t in zip(COLS, toks) if num(t) > 0}
                    flows[code]['_total'] = num(toks[-1])
                break
        if line.startswith('Total exports '):
            toks = line[len('Total exports '):].split()
            totals = {c: num(t) for c, t in zip(COLS, toks)}
            totals['_total'] = num(toks[-1])
    missing = [n for n, c in ROWS.items() if c not in flows]
    if missing or not totals:
        sys.exit(f'Could not parse rows: {missing or "Total exports"}')
    exports_by_year = year_table(txt, 1, EXP_NAMES)
    imports_by_year = year_table(txt, 0,
                                 {n: c for n, c in ROWS.items() if not c.startswith(('OTHER', 'REST'))})
    out = {'year': int(year), 'unit': 'bcm',
           'source': 'Energy Institute, Statistical Review of World Energy '
                     f'{int(year) + 1}: Trade movements {year} as LNG (incl. re-exports)',
           'columns': COLS, 'imports': flows, 'exportTotals': totals,
           'exportsByYear': exports_by_year, 'importsByYear': imports_by_year}
    OUT.write_text(json.dumps(out, indent=1, ensure_ascii=False))
    print(f'Wrote {OUT}: {len(flows)} importer rows, world {totals["_total"]} bcm, '
          f'{len(exports_by_year)} exporter and {len(imports_by_year)} importer series')


if __name__ == '__main__':
    main()
