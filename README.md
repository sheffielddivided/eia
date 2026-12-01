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
| `data/lng/trade.json` | `scripts/fetch-lng-trade.py` | Monthly LNG flows exporter → importer (kt) from UN Comtrade, HS 271111, from 2022. Importer-reported imports are the base; gaps are filled from exporter-reported exports (mirror) and annual imports / 12. Re-exports, confidential origins, landlocked importers and pipeline gas booked as LNG are handled as described in the script docstring |
| `data/lng/comtrade_raw.json` | same | Raw Comtrade rows cache; the last 18 months are refetched each run |

Runs weekly in `update-lng-data.yml`. Uses the `COMTRADE_PRIMARY` secret (falls back to `COMTRADE_SECONDARY` on 401/403), free keys from comtradedeveloper.un.org, if set, otherwise the slower public preview API.
