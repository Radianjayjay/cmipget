# Changelog

All notable changes to `cmipget` will be documented in this file.

## [1.0.0] - 2026-12-28

- **Paper citations & deterministic lockfiles (`cmipget cite`, `cmipget reproduce`)**: Export deterministic `cmipget.lock` bundles (pinned dataset IDs, versions, Handle PIDs, and SHA-256 digests) and generate paper-ready Markdown, BibTeX, CSV, or JSON dataset & software citations; reproduce exact pinned datasets via `cmipget reproduce` with live ESGF STAC/Solr mirror resolution and explicit retraction/supersede warnings.
- **Transfer reliability, HPC readiness & 48-hour live ESGF validation**: Preserve contiguous downloaded prefixes losslessly (truncate-before-replace) when falling back from segmented to single-stream transfers, tolerate cross-node NFS/Lustre `st_dev` changes in `RangeFile`, use single-probe cooldown recovery after HTTP 429/503 without burning queued retry budgets or stalling permanent 404/403 files, reject weak ETags (`W/"..."`), guard `HostHealthTracker` with thread locks, preserve verified fingerprints across pause/resume without trusting unhashed files, use read-only shared locks for `diagnose()`, and prune WAL-mode orphan queues and expired `.plans/`.
- **Catalog cache, WCRP CVs & scientific audit 2.0**: Add 6-hour local catalog caching with stale fallback, resilient WCRP CV sync (`sync-cv`/`cv`), incremental snapshot diffs (`refresh`), offline snapshot queries (`offline`), notify-only release alerts (`subscribe`/`check-subscriptions`), expanded CSV requirements (`table_id`/`branding_suffix`/`region`/`realm`), and upgraded CF scientific audits supporting sub-daily (`1hr`/`3hr`/`6hr`), CMIP7 branding/region grouping, 5-digit `piControl` years, normalized CF calendars, and horizontal/zonal/unstructured grids; fix `validate_netcdf_file` to classify corrupt HDF5 `RuntimeError`/`IndexError` as `corrupt`.
- **Transport-layer SSRF hardening & env-proxy restoration**: Enforce multi-IP DNS-pinned transport SSRF protection (preserving IPv6/IPv4 Happy Eyeballs fallback while blocking multicast, NAT64, scheme-flip redirects, and embedded URL credentials), add an explicit `CMIPGET_ALLOW_FAKE_IP=1` opt-in for TUN fake-IP (`198.18.0.0/15`) transparent proxies, restore `HTTP_PROXY`/`HTTPS_PROXY`/`NO_PROXY` support, validate `drs` layout filenames against path clobbering, and stream Pangeo cloud Zarr CSV catalogs into SQLite off the event loop with upfront space/lock checks.
- **Static-typed Python SDK, 24-tool MCP & Web Download Center**: Replace dynamic model factories with static Pydantic `BaseModel` classes + PEP 561 `py.typed`, make `CMIPClient.*_sync()` Jupyter-safe, add context-budget controls (`summary_only`/`issues_only`/`max_items`), `CMIPGET_ALLOWED_ROOTS`, `adopt_local_files`, `generate_citations`, and `reproduce_lockfile` to MCP (24 tools); redesign the Web Download Center in Liquid Glass + Bento Grid with strict CSP (`style-src 'self'`), placeholder-first search inputs with project-aware categorized CMIP7/CMIP6 datalists, daemon-threaded server timeouts, EOF event tailing, IIFE strict-mode `/center.js`, SSH tunnel hints, and `environment.yml` for conda/mamba users.

## [0.1.4] - 2026-12-22

- Batch small writes and check the saved file against its published SHA-256. Allow cancellation during the final read.
- Write large verified ranges directly to a shared temporary file, with a separate progress map for recovery. Preserve saved range boundaries when concurrency changes. Refuse unrecognized progress maps and clean up verified fallbacks.
- Limit concurrent connections, load modules on demand, stream manifest output and batch journal updates.
- Guide users through data selection, review and approval. Separate active, completed and interrupted transfers, and label directory-wide statistics separately from job progress.
- Add a standalone bilingual download preview, page dashboard file lists, skip unchanged responses and suspend polling in hidden tabs.
- Add a [resource benchmark](docs/benchmarks/README.md) for CPU time, peak memory and process I/O.

## [0.1.3] - 2026-12-21

- Change the project license from MIT to [MITNC-1.0](LICENSE) using the [MIT + NO CLAUDE template](https://github.com/the-shop/mitnc).
- Protect existing checksums and provenance during adoption, retain same-name files by path, and serialize output writers.
- Check requested year ranges and refresh free space for approved jobs. Batch file notifications after manifest writes and run science checks in CI and release verification.

- Separate scheduling, mirror selection, range requests, worker lifecycle and Solr parsing. Keep package versions in machine-readable metadata and omit them from the README and HTML views.
- Recalculate transfer limits and notices after local adoption or repair. Retry conditional ranges once after validator changes when the merged file has a trusted SHA-256. Restrict segment cleanup to byte-range filenames.
- Add Solr search to CLI and MCP exports. Write private executable wget batches and document the CLI and MCP job ID fields.

- Prevent unverified wget resumes, report oversized THREDDS catalogs and expose approval reasons in the dashboard. MCP returns the pending plan ID when approval is missing.
- Add optional job digest checks to CLI controls. Use `--json` for scripted doctor, reconcile and job control output. MCP config supports compact JSON.

- Organize discovery, planning, transfers, jobs, validation and output into packages. Keep the public Python exports and CLI, MCP, dashboard and worker entry points. See the [architecture map](docs/development/architecture.md).

- Retain server retry deadlines across restarts, keep ready files moving during backoff, and resume interrupted merges from intact segments. Keep runtime limits on manual retry and distinguish folder reports from approved plan coverage.
- Supervise background workers, preserve partial files on low disk space and distinguish retry waits from active transfers.
- Bound scheduled file tasks, adjust host concurrency from observed speeds and share a bandwidth cap across a job's streams. Use SQLite WAL for private progress queues on recognized local Linux filesystems.
- Add bulk controls, active range progress, per-host throughput and health, paged files and grouped errors to the bilingual dashboard.
- Compare NetCDF identities and non-time dimensions. Export plan coverage and dataset identifiers in acquisition reports, with JSON and CSV formats.
- Exercise worker termination in the Linux soak test. See the [validation record](docs/validation/production-validation-0.1.3.md) for completed checks and remaining work.

## [0.1.2] - 2026-12-19

- Prevent concurrent transfers to the same output across job stores. Recheck shared files during repair.
- Count only matching SHA-256 checks in `ok`. Show missing digests, size-only checks and pending readability checks separately.
- Check CMIP7 scenario transitions, handle uncertain version metadata and preserve acquisition records on local reuse.

- Reworked bilingual quick starts and agent workflows. MCP clients receive the same workflow during initialization and through the download prompt.

- Integrated search, plan approval, transfers, verification, scientific audits, HTML reports and transfer settings in a bilingual local workspace.

- Fall back to Solr for empty or failed targeted CMIP6 searches and verify CMIP6 versions missing from STAC against the exact Solr series, file and recorded checksum.

- Freeze, inspect and approve plans before starting them by digest. Added portable settings for frozen runs.
- Added a loopback download center with job controls, throughput history, event replay and scientific checks.
- Added endpoint diagnostics, ranked replica evidence, quarantine for invalid temporary data, best-effort sleep inhibition and acquisition reports.
- Added MCP tools for diagnostics, running approved plans, job controls and provenance.

- Recheck completed files on worker restart, resume saved ranges and time out stalled responses.
- Reconcile multiple manifests with frozen plans and emit a single JSON result on audit or repair failure.
- Plan independent CSV rows, review empty results, track discovery and transfer health separately and export numbered CSV or IDM batches.
- Record runtime, plan scope, session traffic and handoff commands. MCP cancellation now checks the reviewed plan digest.

- Added a private SQLite transfer queue, JSONL events, delayed recovery, repair and loopback monitoring.
- Scheduled blocks across mirrors with per-host concurrency limits and resume after segment count changes. Transfer byte counts now include payload received on failed attempts and exclude inherited bytes.
- Added optional CMIP6 Solr discovery, URL cleanup, directory adoption and per-file callbacks.
- Added optional NetCDF verification, local scientific audits and HTML reports.
- Added MCP tools for diagnosis, background repair and scientific audits. Background transfers default to segmented downloads with five delayed recovery rounds.

## [0.1.0] - 2026-11-28

### Added
- Unified CMIP7 and CMIP6 data discovery and download engine on ESGF-NG STAC APIs (`discovery.west.esgf.io` and `discovery.east.esgf.io`).
- Four entrypoints sharing one Pydantic schema and safety guardrails: Python SDK (`CMIPClient`), CLI (`cmipget ... --json` with `acccmip6`-style aliases), MCP stdio server (`cmipget mcp`), and bundled Agent Skill (`cmipget-agent`).
- Cross-generation CMIP6↔CMIP7 semantic hints and CN/EN climate term resolution (`cmipget check`).
- Two-phase safe planning (`plan` -> `download`) with ambiguity warnings, `--one-member`, `--complete`, `--with-cell-measures`, year-range filtering, and 10 GB large-batch confirmation guard.
- Resilient async downloader with `.part` HTTP Range resume, toggleable multi-segment Range acceleration (`--segmented`), SHA-256 checksum verification, cross-node and checksum-verified CMIP6 Solr replica fallback, persistent host health/EWMA ranking, custom mirrors (`--mirror`), read-only local pool reuse (`--local-root`), and detached background jobs (`--background`).
- Opt-in THREDDS/time-gap probing (`--probe-missing`), offline manifest verification (`cmipget verify`), online retraction/update auditing (`cmipget audit`), external list exports (`urls`, `aria2c`, `wget`, `globus`, `opendap`, `kerchunk`), and Pangeo GCS/AWS CMIP6 cloud Zarr search/materialization (`cmipget cloud`, optional `cmipget[cloud]`).
- Security and portability hardening: SSRF guards on untrusted discovery endpoints, same-origin redirects and response caps, per-component symlink containment, cross-process file locks, portable relative paths in `manifest.json`, and environment-isolated proxy passing for background workers.
