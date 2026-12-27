# Architecture

The public Python surface is exported by [cmipget](../../src/cmipget/__init__.py). Prefer these imports in applications. Implementation modules may move between versions. The CLI, dashboard and MCP adapters share the client, approved-plan operations and transfer code.

| Change | Start here |
|---|---|
| Public data and settings schemas (`py.typed` static Pydantic models) | [models](../../src/cmipget/models.py) |
| File locks, atomic writes, disk checks, URL and path validation | [core](../../src/cmipget/core) |
| STAC and Solr search, cloud catalog, parsing and remote audits | [discovery](../../src/cmipget/discovery) |
| Destinations, plan construction, frozen plans and approvals | [planning](../../src/cmipget/planning) |
| Ready and delayed work, replica selection, HTTP streams, ranges and rate limits | [transfer](../../src/cmipget/transfer) |
| Job controls, supervisor, worker, SQLite journal and repair | [jobs](../../src/cmipget/jobs) |
| Manifests, hashes, NetCDF checks, diagnostics and cross-directory reconciliation | [validation](../../src/cmipget/validation) |
| Report formats, citations/lockfiles, export and postprocessing | [output](../../src/cmipget/output) |
| Command groups, tool registration and dashboard HTTP handlers | [cli](../../src/cmipget/cli), [mcp](../../src/cmipget/mcp), [web](../../src/cmipget/web) |

## Following one transfer

1. [CMIPClient](../../src/cmipget/client.py) resolves the query, searches catalogs and prepares a plan. [Solr search](../../src/cmipget/discovery/solr.py) builds filters, reads bounded response pages and groups file replicas by dataset. Inspect coverage, volume, available space and warnings.
2. [Approval](../../src/cmipget/planning/approval.py) records a frozen plan and its confirmation separately. [Operations](../../src/cmipget/operations.py) checks the saved plan again before submitting it.
3. The foreground path calls [download_plan](../../src/cmipget/transfer/scheduler.py). The background path persists job metadata and launches `python -m cmipget._job_worker`. The supervisor restarts an unexpectedly terminated worker. The [worker](../../src/cmipget/jobs/worker.py) verifies the plan and settings, then monitors pause, cancellation, priority and disk space. Both paths reach the same scheduler.
4. The scheduler holds a writer lease per destination and queues delayed retries separately. [The engine](../../src/cmipget/transfer/engine.py) picks mirrors, validates temporary files and commits them. [Segmented transfers](../../src/cmipget/transfer/segmented.py) recover saved ranges, share a bounded worker queue and check the merged file. Keep the lease until outstanding writer threads have stopped.
5. The private SQLite journal tracks work in progress. The output manifest records acquired files. Verification compares local files with manifest entries. Plan-scoped reports additionally check the selected plan.

## Boundaries

Keep command parsing and formatting in adapters. Domain code must not import the CLI, MCP or web server. Keep core independent of domain and presentation code. The architecture tests check module dependencies, cycles and documentation links.

The dashboard has no JavaScript build step. [The server](../../src/cmipget/web/server.py) assembles a fixed ordered list of CSS and JavaScript files at startup. The library view shares the local data, science and report controls. Register new assets explicitly and test both language settings. The standalone [project overview](../cmipget_overview.html) is published separately at both existing Pages URLs.

When changing the journal, job metadata, CLI options or MCP schemas, test an upgrade from an earlier installation. Preserve the worker module path, plan digest inputs, partial-file names and existing approval checks.
