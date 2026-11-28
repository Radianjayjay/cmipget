# Changelog

All notable changes to `cmipget` will be documented in this file.

## [0.1.0] - 2026-11-28

### Added
- Unified CMIP7 and CMIP6 data discovery and download engine on ESGF-NG STAC APIs (`discovery.west.esgf.io` and `discovery.east.esgf.io`).
- Four entrypoints sharing one Pydantic schema and safety guardrails: Python SDK (`CMIPClient`), CLI (`cmipget ... --json` with `acccmip6`-style aliases), MCP stdio server (`cmipget mcp`), and bundled Agent Skill (`cmipget-agent`).
- Cross-generation CMIP6↔CMIP7 semantic hints and CN/EN climate term resolution (`cmipget check`).
- Two-phase safe planning (`plan` -> `download`) with ambiguity warnings, `--one-member`, `--complete`, `--with-cell-measures`, year-range filtering, and 10 GB large-batch confirmation guard.
- Resilient async downloader with `.part` HTTP Range resume, toggleable multi-segment Range acceleration (`--segmented`), SHA-256 checksum verification, cross-node and checksum-verified CMIP6 Solr replica fallback, persistent host health/EWMA ranking, custom mirrors (`--mirror`), read-only local pool reuse (`--local-root`), and detached background jobs (`--background`).
- Opt-in THREDDS/time-gap probing (`--probe-missing`), offline manifest verification (`cmipget verify`), online retraction/update auditing (`cmipget audit`), external list exports (`urls`, `aria2c`, `wget`, `globus`, `opendap`, `kerchunk`), and Pangeo GCS/AWS CMIP6 cloud Zarr search/materialization (`cmipget cloud`, optional `cmipget[cloud]`).
- Security and portability hardening: SSRF guards on untrusted discovery endpoints, same-origin redirects and response caps, per-component symlink containment, cross-process file locks, portable relative paths in `manifest.json`, and environment-isolated proxy passing for background workers.
