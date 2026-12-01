# eia

Data collection (GitHub Actions) and pages for EIA, Eurostat and European gas data.

## STEO (Short-Term Energy Outlook)

| File | Script | Content |
|---|---|---|
| `data/eia/steo.json` | `scripts/fetch-steo.py` | Current STEO release, Tables 3a and 3c (world oil balance), monthly/quarterly/annual, from the EIA API |
| `data/eia/steo_vintages.json` | `scripts/fetch-steo-vintages.py` | Earlier STEO releases (last 24 months), same series, from EIA's archive of STEO workbooks (`https://www.eia.gov/outlooks/steo/archives/<mon><yy>_base.xlsx`); the API only serves the current release. Quarterly and annual values are derived as in the API (day-weighted averages, inventories at end of period). Each series is stored as `[first period, values]`. Only missing releases are downloaded. Needs `openpyxl` |

Both run daily in `update-eia-data.yml`. ncs-production copies them (`fetch_eugas.py`) to Macro → Oil market.

## LNG trade (lng.html)

| File | Script | Content |
|---|---|---|
| `data/lng/trade.json` | `scripts/fetch-lng-trade.py` | Monthly LNG flows exporter → importer (kt) from 2022, with a source flag per flow and per-month metadata (modelled volume, missing large buyers, preliminary flag) |
| `data/lng/comtrade_raw.json` | same | Raw UN Comtrade rows (HS 271111); the last 18 months are refetched each run |
| `data/lng/jodi_raw.json` | same | JODI-Gas monthly LNG import/export totals per country (KTONS, TJ or million m³), from the JODI publisher API (no key) |
| `data/lng/comext_raw.json` | same | Eurostat Comext (DS-045409) EU members' LNG imports by origin (kg); used instead of Comtrade for EU members where available |
| `data/lng/benchmark_ei.json` | `scripts/parse-ei-lng-matrix.py` | Energy Institute Statistical Review: LNG trade matrix for the latest year plus annual LNG imports/exports per country (bcm). Updated by hand each summer (the EI site blocks automated downloads): `python3 scripts/parse-ei-lng-matrix.py <Statistical-Review.pdf>` |
| `data/lng/revisions.json` | `scripts/fetch-lng-trade.py` | Revision log: a snapshot of the last 18 months (total, by source, top countries) whenever the estimates change |
| `data/lng/health.json` | same | Result of the run's checks: latest month per source, failed calls, warnings (stale sources, possible new producers) and fatal problems |

Method: importer-reported Comtrade imports are the base; gaps are filled from exporter-reported exports (mirror), annual imports / 12, and finally JODI totals: an importer's JODI total minus what Comtrade gives is spread over origins by its recent origin mix, capped by each exporter's JODI total (matrix balancing). JODI units are converted (1 Mt = 54.4 PJ = 1.36 bcm) and calibrated per country: importers against Comtrade, exporters against the Energy Institute's annual exports for years before the benchmark year. Modelled volume is spread by each importer's own/annual origin mix; importers without representative own data use the EI matrix mix. The benchmark year's flows are compared with the EI matrix (`benchmark` in trade.json), leaving out importers that used the EI mix. Re-exports, confidential origins, landlocked importers, pipeline gas booked as LNG and one-off customs bookings are handled as described in the script docstring.

Checks: the run fails without overwriting `trade.json` when more than 3 Comtrade calls fail, when a month older than 12 months changes total by more than 3 % (15 % for newer, non-preliminary months), when months disappear, or when a full year falls outside 300-520 Mt. The workflow then opens (or comments on) an issue; warnings get their own issue. After a deliberate method change, run the workflow manually with **force** checked.

Runs weekly in `update-lng-data.yml`. Uses the `COMTRADE_PRIMARY` secret (falls back to `COMTRADE_SECONDARY` on 401/403), free keys from comtradedeveloper.un.org, if set, otherwise the slower public preview API.
