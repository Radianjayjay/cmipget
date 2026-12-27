# CMIP7 vs CMIP6 Quick Reference

## Key Metadata Differences

| Concept | CMIP6 | CMIP7 (`MIP-DRS7`) |
|---|---|---|
| Table ID | `table_id` (e.g. `Amon`, `Omon`) | Removed; use `frequency` + `realm` + `branding_suffix` |
| Variable ID | `variable_id` + `table_id` | `variable_id` + `variable_branding_suffix` (e.g. `tas` + `tavg-h2m-hxy-u`) |
| Region | Not in DRS | `region` (e.g. `glb`, `nh`, `sh`, `grl`, `ata`, `30S-90S`) |
| Member | `variant_label` / `member_id` | `variant_label` (e.g. `r1i1p1f1`) |

## Scenario Mapping Hints

| Emissions Level | CMIP6 `experiment_id` | CMIP7 `experiment_id` (concentration / emission driven) |
|---|---|---|
| Historical | `historical`, `esm-hist` | `historical`, `esm-hist` |
| Very Low | `ssp119` | `scen7-vl`, `esm-scen7-vl` |
| Low | `ssp126` | `scen7-l`, `esm-scen7-l`, `scen7-ln`, `esm-scen7-ln` |
| Medium | `ssp245` | `scen7-m`, `esm-scen7-m`, `SSP2-com-CMIP7`, `esm-SSP2-com-CMIP7` |
| Medium-High | `ssp370` | `scen7-ml`, `esm-scen7-ml` |
| High | `ssp585` | `scen7-h`, `esm-scen7-h` |

## Common CN/EN Variables

- 地表气温 / surface air temperature: `tas` (max: `tasmax`, min: `tasmin`)
- 降水 / precipitation: `pr`
- 海表温度 / SST: `tos`
- 海表盐度 / SSS: `sos`
- 海平面高度 / SSH: `zos`
- 海平面气压 / SLP: `psl`
- 位势高度 / geopotential height: `zg`
- 纬向风 / zonal wind: `ua` (surface: `uas`)
- 经向风 / meridional wind: `va` (surface: `vas`)
- 比湿 / specific humidity: `huss` (`hus` on pressure levels)
- 相对湿度 / relative humidity: `hurs` (`hur` on pressure levels)
- 海冰密集度 / sea ice concentration: `siconc`

## ESGF-NG STAC & WCRP CV Notes

- `cmipget` queries `discovery.west.esgf.io` (`cmip7`/`cmip6`) and `discovery.east.esgf.io` (`CMIP7`/`CMIP6`) with automatic failover, and falls back to Solr for targeted CMIP6 queries when STAC fails or returns zero hits.
- Sync the latest official WCRP Controlled Vocabularies instead of relying only on static tables: `cmipget catalog sync-cv -p cmip7 --json` and `cmipget catalog cv -p cmip7 --json` (or MCP `manage_catalog(action="sync_cv"|"cv")`).
- Several ESGF data servers support HTTP `206 Partial Content` without advertising `Accept-Ranges`; `cmipget download --segmented` probes `Range: bytes=0-0` directly and falls back losslessly to single-stream if Range is rejected.
