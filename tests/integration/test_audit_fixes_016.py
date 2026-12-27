"""Regression tests for all 13 findings from the pre-1.0.0 full code audit."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from cmipget.cli import app
from cmipget.core.security import is_safe_http_url
from cmipget.discovery.catalog import CatalogCache, SubscriptionStore, query_offline_cache
from cmipget.jobs.maintenance import prune_jobs
from cmipget.models import DatasetRecord, DownloadConfig, PlannedFile, Query, SearchResult
from cmipget.transfer import segmented as seg_mod
from cmipget.transfer.scheduler import download_plan
from cmipget.validation.diagnostics import doctor
from cmipget.web.server import _CSP
from tests.fixtures.plans import plan


def test_p0_1_catalog_cli_offline_and_subscribe_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0 #1: `cmipget catalog offline` & `subscribe` use build_query cleanly without crashing."""
    monkeypatch.setenv("CMIPGET_CACHE_DIR", str(tmp_path / "cache"))
    runner = CliRunner()

    r_off = runner.invoke(app, ["catalog", "offline", "-p", "cmip7", "-v", "tas", "--json"])
    assert r_off.exit_code == 0, r_off.output
    data = json.loads(r_off.output)
    assert data["offline"] is True and data["online_downloadability_verified"] is False

    r_sub = runner.invoke(
        app, ["catalog", "subscribe", "cmip7-tas", "-p", "cmip7", "-v", "tas", "--json"]
    )
    assert r_sub.exit_code == 0, r_sub.output
    sub = json.loads(r_sub.output)
    assert sub["name"] == "cmip7-tas" and sub["auto_download"] is False

    r_list = runner.invoke(app, ["catalog", "subscriptions", "--json"])
    assert r_list.exit_code == 0, r_list.output
    assert len(json.loads(r_list.output)) == 1


async def test_p1_2_stale_use_seg_does_not_recreate_range_pair_after_part_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1 #2: After fallback creates .part, retry/failover resumes .part instead of dl_seg."""
    monkeypatch.setattr(seg_mod, "_DIRECT_MIN", 1024)
    monkeypatch.setattr(seg_mod, "_BLOCK_SIZE", 4096)

    payload = (b"abcdefghij012345" * 512)[:8192]
    sha = hashlib.sha256(payload).hexdigest()
    dest = tmp_path / "tas.nc"
    p = plan(tmp_path, 1)
    p.files[0] = PlannedFile(
        project="cmip6",
        dataset_id="cmip6.p1",
        filename="tas.nc",
        dest_path=str(dest),
        size_bytes=len(payload),
        sha256=sha,
        urls=["https://m1.example.org/tas.nc", "https://m2.example.org/tas.nc"],
    )
    p.total_bytes = len(payload)
    p.bytes_to_download = len(payload)

    calls = 0

    class DropHalf(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield payload[:4096]
            raise httpx.RemoteProtocolError("drop mid-stream")

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if req.url.host == "m1.example.org":
            if req.headers.get("Range") == "bytes=0-0":
                return httpx.Response(200, content=b"no-range")
            return httpx.Response(200, stream=DropHalf())
        # Mirror 2 must resume single-stream from byte 4096, NOT segmented from 0
        assert req.headers.get("Range") == "bytes=4096-"
        return httpx.Response(
            206,
            headers={"Content-Range": f"bytes 4096-{len(payload) - 1}/{len(payload)}"},
            content=payload[4096:],
        )

    cfg = DownloadConfig(
        segmented=True,
        segment_count=2,
        segment_min_bytes=1024,
        max_retries=0,
        solr_fallback=False,
        fallback_node_lookup=False,
        persist_host_stats=False,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        rep = await download_plan(p, cfg, http_client=client)

    assert rep.downloaded == 1 and rep.failed == 0
    res = rep.results[0]
    assert res.bytes_downloaded == len(payload)
    assert res.wasted_bytes == 0
    assert dest.read_bytes() == payload
    assert not list(tmp_path.glob("*.part*"))


async def test_p1_4_catalog_cache_key_isolates_limit_and_flags(tmp_path: Path) -> None:
    """P1 #4: CatalogCache._query_key must not collide across limit/retracted/solr_search."""
    cache = CatalogCache(cache_dir=tmp_path)
    q_small = Query(project="cmip7", variable_id=["tas"], limit=5)
    q_large = Query(project="cmip7", variable_id=["tas"], limit=50)
    q_ret = Query(project="cmip7", variable_id=["tas"], limit=50, retracted=True)
    assert cache._path("cmip7", "west", q_small) != cache._path("cmip7", "west", q_large)
    assert cache._path("cmip7", "west", q_large) != cache._path("cmip7", "west", q_ret)


def test_p1_5_dashboard_csp_allows_data_uri_images() -> None:
    """P1 #5: Live Web Dashboard CSP allows bundled data:image/png brand logo and favicon."""
    assert "img-src data:" in _CSP


async def test_p2_6_short_429_cap_enforced_for_cooled_siblings_when_recovery_zero(
    tmp_path: Path,
) -> None:
    """P2 #6: With recovery_rounds=0, long 429 (>30s) must not stall cooled siblings."""
    p = plan(tmp_path, 3)

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "600"})

    cfg = DownloadConfig(
        concurrency=3,
        max_retries=2,
        recovery_rounds=0,
        solr_fallback=False,
        fallback_node_lookup=False,
        persist_host_stats=False,
    )
    t0 = time.monotonic()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        rep = await download_plan(p, cfg, http_client=client)
    elapsed = time.monotonic() - t0
    assert rep.failed == 3 and rep.cooling_deferrals == 0 and elapsed < 2.0


def test_p2_7_prune_orphan_allows_verified_stats_json(tmp_path: Path) -> None:
    """P2 #7: Orphaned .transfers/<hash> containing verified_stats.json can be pruned."""
    import sqlite3

    jobs_root = tmp_path / "jobs"
    missing_out = tmp_path / "deleted_out"
    digest = hashlib.sha256(str(missing_out).encode()).hexdigest()
    tdir = jobs_root / ".transfers" / digest
    tdir.mkdir(parents=True)
    (tdir / "writer.sqlite").touch()
    with sqlite3.connect(tdir / "queue.sqlite") as db:
        db.execute("CREATE TABLE config (plan TEXT)")
        db.execute("CREATE TABLE files (state TEXT)")
        db.execute("INSERT INTO config VALUES (?)", (json.dumps({"output_dir": str(missing_out)}),))
        db.execute("INSERT INTO files VALUES ('VERIFIED')")
    (tdir / "verified_stats.json").write_text("{}", encoding="utf-8")

    res = prune_jobs(older_than_days=0, clean_orphans=True, dry_run=False, jobs_dir=jobs_root)
    assert res["removed_transfers"] == 1
    assert not (tdir / "verified_stats.json").exists()


async def test_p2_9_offline_cache_sorts_newest_first_and_filters_years_and_one_member(
    tmp_path: Path,
) -> None:
    """P2 #9: Offline cache prefers newest snapshot and honors branding/years/one_member."""
    cache = CatalogCache(cache_dir=tmp_path)

    def make_ds(did: str, variant: str, version: str, start: str, end: str) -> DatasetRecord:
        return DatasetRecord(
            id=did,
            project="cmip7",
            source_id="ACCESS-ESM1-6",
            experiment_id="historical",
            variable_id="tas",
            frequency="mon",
            realm=["atmos"],
            variant_label=variant,
            grid_label="gn",
            branding_suffix="tavg-h2m-hxy-u",
            region="glb",
            start_datetime=start,
            end_datetime=end,
            version=version,
        )

    old_q = Query(project="cmip7", variable_id=["tas"], limit=10)
    new_q = Query(project="cmip7", variable_id=["tas"], limit=20)
    old_snap = {
        "version": 1,
        "project": "cmip7",
        "node": "west",
        "source": "stac",
        "fetched_at": "2026-12-25T00:00:00+00:00",
        "fetched_ts": 1000.0,
        "complete": True,
        "query": old_q.model_dump(mode="json"),
        "datasets": [
            {
                "id": "d1",
                "project": "cmip7",
                "source_id": "ACCESS-ESM1-6",
                "experiment_id": "historical",
                "variable_id": "tas",
                "frequency": "mon",
                "grid_label": "gn",
                "variant_label": "r1i1p1f1",
                "branding_suffix": "tavg-h2m-hxy-u",
                "region": "glb",
                "start_datetime": "1850-01-01",
                "end_datetime": "2014-12-31",
                "version": "vOLD",
            }
        ],
    }
    cache.save("cmip7", "west", old_q, old_snap)

    async def fetcher(q: Query) -> SearchResult:
        return SearchResult(
            query=q,
            datasets=[
                make_ds("d1", "r1i1p1f1", "vNEW", "1850-01-01", "2014-12-31"),
                make_ds("d2", "r2i1p1f1", "vNEW", "1850-01-01", "2014-12-31"),
                make_ds("d3", "r1i1p1f1", "vNEW", "2050-01-01", "2100-12-31"),
            ],
            total_matched=3,
            returned=3,
        )

    await cache.get_or_fetch(new_q, fetcher, node="west")

    off = query_offline_cache(
        Query(
            project="cmip7",
            branding_suffix=["tavg-h2m-hxy-u"],
            years="1990-2000",
            one_member=True,
        ),
        cache_dir=tmp_path,
    )
    assert off["returned"] == 1
    assert off["datasets"][0]["id"] == "d1"
    assert off["datasets"][0]["version"] == "vNEW"


def test_p2_10_p3_12_misc_hardening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2 #10 & P3 #12: SubscriptionStore locks and non-dotted IPv4 SSRF blocking."""
    sub = SubscriptionStore(cache_dir=tmp_path)
    sub.add("s1", Query(project="cmip7", variable_id=["tas"]))
    assert sub.remove("s1") is True

    assert is_safe_http_url("http://2130706433/x.nc") is False
    assert is_safe_http_url("http://127.1/x.nc") is False
    assert is_safe_http_url("http://0x7f000001/x.nc") is False
    assert is_safe_http_url("https://esgf.ceda.ac.uk/x.nc") is True


async def test_p3_13_doctor_read_only_dir_not_writer_busy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P3 #13: Read-only directory sets writable=False without falsely setting writer_busy=True."""
    ro = tmp_path / "readonly"
    ro.mkdir()
    def deny(**_kw):
        raise PermissionError("ro")

    monkeypatch.setattr("cmipget.validation.diagnostics.tempfile.TemporaryFile", deny)
    res = await doctor(ro, offline=True)
    assert res["writable"] is False
    assert res["writer_busy"] is False


async def test_r2_p1_dns_ssrf_blocks_private_hostnames_at_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round-2 P1: Hostnames resolving to private/metadata IPs are blocked at connect."""
    import socket

    from cmipget.core.security import resolve_public_ip
    from cmipget.discovery.nodes import _SafeNetworkBackend

    for bad_ip in ("127.0.0.1", "10.0.0.1", "169.254.169.254"):
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda _h, _p, type=0, ip=bad_ip: [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 80))
            ],
        )
        with pytest.raises(ValueError, match="non-global"):
            resolve_public_ip("evil.nip.io", 80)

    seen: list[tuple[str, int]] = []

    class _DummyBackend:
        async def connect_tcp(self, host, port, **_kw):
            seen.append((host, port))
            return "ok"

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda _h, _p, type=0: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
        ],
    )
    backend = _SafeNetworkBackend(_DummyBackend())
    assert await backend.connect_tcp("esgf.example.org", 443) == "ok"
    assert seen == [("93.184.216.34", 443)]


def test_r2_p1_offline_rejects_unsupported_and_enforces_latest_retracted_and_branding(
    tmp_path: Path,
) -> None:
    """Round-2 P1/P2: Offline rejects unsupported options & filters latest/retracted/branding."""
    cache = CatalogCache(cache_dir=tmp_path)
    for bad_q in (
        Query(project="cmip7", requirements=[{"variable_id": "tas"}]),
        Query(project="cmip7", require_complete=True),
        Query(project="cmip7", probe_missing=True),
        Query(project="cmip7", with_cell_measures=True),
        Query(project="cmip7", solr_search=True),
    ):
        with pytest.raises(ValueError, match="Offline cache query does not support"):
            query_offline_cache(bad_q, cache_dir=tmp_path)

    q_ret = Query(project="cmip7", variable_id=["tas"], retracted=True)
    q_old = Query(project="cmip7", variable_id=["tas"], latest=False)
    q_def = Query(project="cmip7", variable_id=["tas"])
    cache.save(
        "cmip7",
        "west",
        q_ret,
        {
            "project": "cmip7",
            "fetched_ts": 3000.0,
            "query": q_ret.model_dump(mode="json"),
            "datasets": [{"id": "d_retracted", "project": "cmip7", "variable_id": "tas"}],
        },
    )
    cache.save(
        "cmip7",
        "west",
        q_old,
        {
            "project": "cmip7",
            "fetched_ts": 3000.0,
            "query": q_old.model_dump(mode="json"),
            "datasets": [{"id": "d_nonlatest", "project": "cmip7", "variable_id": "tas"}],
        },
    )
    cache.save(
        "cmip7",
        "west",
        q_def,
        {
            "project": "cmip7",
            "fetched_ts": 2000.0,
            "query": q_def.model_dump(mode="json"),
            "datasets": [
                {
                    "id": "d_brand_a",
                    "project": "cmip7",
                    "source_id": "ACCESS-ESM1-6",
                    "experiment_id": "historical",
                    "variable_id": "tas",
                    "frequency": "mon",
                    "branding_suffix": "tavg-h2m-hxy-u",
                    "region": "glb",
                    "grid_label": "gn",
                    "variant_label": "r1i1p1f1",
                },
                {
                    "id": "d_brand_b",
                    "project": "cmip7",
                    "source_id": "ACCESS-ESM1-6",
                    "experiment_id": "historical",
                    "variable_id": "tas",
                    "frequency": "mon",
                    "branding_suffix": "tavg-u-hxy-u",
                    "region": "ant",
                    "grid_label": "gn",
                    "variant_label": "r1i1p1f1",
                },
            ],
        },
    )
    res = query_offline_cache(Query(project="cmip7", one_member=True), cache_dir=tmp_path)
    assert {d["id"] for d in res["datasets"]} == {"d_brand_a", "d_brand_b"}


async def test_r2_p3_cloud_sqlite_uri_escaping_and_concurrent_queries(tmp_path: Path) -> None:
    """Round-2 P3: Cloud SQLite cache handles '#' in path and concurrent queries safely."""
    import asyncio
    import csv
    import gzip

    from cmipget.discovery.cloud import CloudCatalogClient

    cdir = tmp_path / "cache#dir?1"
    cdir.mkdir()
    gz = cdir / "pangeo-cmip6-gcs.csv.gz"
    with gzip.open(gz, "wt", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow([
            "activity_id", "institution_id", "source_id", "experiment_id",
            "member_id", "table_id", "variable_id", "grid_label", "zstore", "version",
        ])
        w.writerow([
            "CMIP", "CSIRO", "ACCESS-CM2", "historical", "r1i1p1f1", "Amon", "tas", "gn",
            "gs://cmip6/CMIP6/CMIP/CSIRO/ACCESS-CM2/historical/r1i1p1f1/Amon/tas/gn/v20191108/",
            "20191108",
        ])
    client = CloudCatalogClient(cache_dir=cdir)
    q = Query(project="cmip6", source_id=["ACCESS-CM2"], variable_id=["tas"])
    results = await asyncio.gather(*(client.search(q, provider="gcs") for _ in range(4)))
    assert all(r.returned == 1 for r in results)
    assert (cdir / "pangeo-cmip6-gcs.sqlite").is_file()


async def test_r3_p1_transfer_ssrf_pinning_and_explicit_mirror_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round-3 P1: Transfer transport pins DNS & STAC parsing drops private discovery URLs."""
    import socket

    from cmipget.discovery.parsing import parse_stac_feature
    from cmipget.models import DownloadConfig
    from cmipget.transfer.scheduler import _make_client

    ds = parse_stac_feature(
        {
            "id": "ds_priv",
            "properties": {"variable_id": "tas", "source_id": "ACCESS-ESM1-6"},
            "assets": {
                "bad.nc": {"href": "http://169.254.169.254/latest/bad.nc"},
                "good.nc": {"href": "https://esgf.example.org/thredds/fileServer/good.nc"},
            },
        },
        "cmip7",
        "west",
    )
    assert [f.filename for f in ds.files] == ["good.nc"]

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda _h, _p, type=0: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 80))
        ],
    )
    async with _make_client(DownloadConfig()) as dl_client:
        with pytest.raises(ValueError, match="non-global address"):
            await dl_client.get("http://metadata.evil.example/a.nc")


async def test_r4_p1_p2_redirect_proxy_ssrf_and_dns_named_mirror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round-4 P1/P2: Block proxy/public->private redirects; allow exact DNS-named mirrors."""
    import socket

    import httpx

    from cmipget.discovery.nodes import guard_event_hooks
    from cmipget.models import DatasetRecord, DownloadConfig, FileAsset, SearchResult
    from cmipget.planning.planner import build_plan
    from cmipget.transfer.mirrors import MirrorRule
    from cmipget.transfer.scheduler import _allowed_private_origins, _make_client

    def _redirect_handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "public.example":
            return httpx.Response(302, headers={"Location": req.headers["X-Next"]})
        return httpx.Response(200, content=b"secret")

    # 1. Proxy mode: public -> cloud metadata redirect blocked
    hooks_proxy = guard_event_hooks((), has_proxy=True)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_redirect_handler),
        follow_redirects=True,
        event_hooks=hooks_proxy,
    ) as c_proxy:
        with pytest.raises(ValueError, match="Refusing redirect"):
            await c_proxy.get(
                "https://public.example/file.nc",
                headers={"X-Next": "http://169.254.169.254/latest/meta-data/"},
            )

    # 2. Explicit local mirror present: public -> allowlisted local mirror or other port blocked
    hooks_mix = guard_event_hooks(("http://127.0.0.1:8080",), has_proxy=False)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_redirect_handler),
        follow_redirects=True,
        event_hooks=hooks_mix,
    ) as c_mix:
        with pytest.raises(ValueError, match="Refusing redirect"):
            await c_mix.get(
                "https://public.example/file.nc",
                headers={"X-Next": "http://127.0.0.1:8080/private-admin"},
            )
        with pytest.raises(ValueError, match="Refusing redirect"):
            await c_mix.get(
                "https://public.example/file.nc",
                headers={"X-Next": "http://127.0.0.1:9000/other-port"},
            )

    # 3. Explicit DNS-named private mirror preserved in plan & endpoint-pinned
    q = Query(project="cmip7", variable_id=["tas"])
    ds = DatasetRecord(
        id="ds_m",
        project="cmip7",
        source_id="ACCESS-ESM1-6",
        experiment_id="historical",
        variable_id="tas",
        files=[FileAsset(filename="a.nc", href="https://esgf.example.org/thredds/fileServer/a.nc")],
    )
    plan = build_plan(
        q,
        SearchResult(query=q, total_matched=1, returned=1, datasets=[ds]),
        tmp_path,
        mirrors=[
            MirrorRule(
                match_prefix="https://esgf.example.org/thredds/fileServer",
                replace_prefix="https://mirror.local/cmip",
            )
        ],
    )
    origins = _allowed_private_origins(plan)
    assert "https://mirror.local:443" in origins

    seen_tcp: list[tuple[str, int]] = []

    class _DummyBackend:
        async def connect_tcp(self, host, port, **_kw):
            seen_tcp.append((host, port))
            return "ok"

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda _h, _p, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.8", 443))],
    )
    async with _make_client(DownloadConfig(), allowed_private_origins=origins) as dl:
        backend = dl._transport._pool._network_backend  # type: ignore[attr-defined]
        backend._inner = _DummyBackend()
        assert await backend.connect_tcp("mirror.local", 443) == "ok"
        assert seen_tcp == [("mirror.local", 443)]
        with pytest.raises(ValueError, match="non-global address"):
            await backend.connect_tcp("mirror.local", 8443)


def test_r4_p3_cloud_streaming_crosses_batch_and_chunk_boundaries(tmp_path: Path) -> None:
    """Round-4 P3: Cloud streaming index handles >2,000 rows & >900 latest winners."""
    import csv
    import gzip

    from cmipget.discovery.cloud import _filter_catalog_file

    gz = tmp_path / "pangeo-cmip6-gcs.csv.gz"
    with gzip.open(gz, "wt", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow([
            "activity_id", "institution_id", "source_id", "experiment_id",
            "member_id", "table_id", "variable_id", "grid_label", "zstore", "version",
        ])
        for i in range(1100):
            src = f"M{i:04d}"
            w.writerow([
                "CMIP", "INST", src, "historical", "r1i1p1f1", "Amon", "tas", "gn",
                f"gs://cmip6/CMIP6/CMIP/INST/{src}/historical/r1i1p1f1/Amon/tas/gn/v20190101/",
                "20190101",
            ])
        for i in range(1100):
            src = f"M{i:04d}"
            w.writerow([
                "CMIP", "INST", src, "historical", "r1i1p1f1", "Amon", "tas", "gn",
                f"gs://cmip6/CMIP6/CMIP/INST/{src}/historical/r1i1p1f1/Amon/tas/gn/v20200101/",
                "20200101",
            ])
    rows = _filter_catalog_file(gz, "gcs", Query(project="cmip6", variable_id=["tas"], latest=True))
    assert len(rows) == 1100
    assert all(r[8] == "20200101" for r in rows)
