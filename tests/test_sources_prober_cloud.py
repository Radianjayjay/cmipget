from __future__ import annotations

import builtins
import gzip
import hashlib
import io
import json
import os
import sys
import types
from pathlib import Path

import httpx
import pytest

from cmipget.cloud import (
    CloudCatalogClient,
    CloudUnavailableError,
    materialize_cloud_store,
    validate_zstore,
)
from cmipget.downloader import download_plan
from cmipget.exporter import export_plan
from cmipget.models import (
    CloudStoreRecord,
    DatasetRecord,
    DownloadConfig,
    FileAsset,
    Query,
    SearchResult,
)
from cmipget.planner import build_plan, verify_manifest, write_cloud_manifest_entry
from cmipget.prober import probe_thredds_catalog, probe_time_gaps
from cmipget.semantics import filter_complete_series
from cmipget.sources import (
    HostHealthTracker,
    expand_mirror_urls,
    is_safe_http_url,
    load_local_roots,
    load_mirror_rules,
    lookup_solr_replicas,
    parse_mirror_spec,
)
from cmipget.stac import ESGFStacClient


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# P0: HostHealthTracker, Solr replicas, Custom mirrors, Local pool, Downloader
# ---------------------------------------------------------------------------


def test_host_health_tracker_recovery_decay_and_persistence(tmp_path: Path) -> None:
    stats_file = tmp_path / "host_stats.json"
    tracker = HostHealthTracker(persist_path=stats_file)
    slow = "https://slow.example.org/f.nc"
    fast = "https://fast.example.org/f.nc"
    unseen = "https://new.example.org/f.nc"
    flaky = "https://flaky.example.org/f.nc"

    tracker.record_success(slow, 1_000_000, 10.0)
    tracker.record_success(fast, 1_000_000, 1.0)
    # Single 404 on partial mirror -> hard=False -> should NOT permanently poison host
    tracker.record_failure(fast, hard=False)
    assert tracker.is_penalized(fast) is False

    # 2 consecutive soft failures on a host that previously succeeded MUST demote it!
    tracker.record_success(flaky, 1_000_000, 0.5)
    tracker.record_failure(flaky, hard=False)
    tracker.record_failure(flaky, hard=False)
    assert tracker.is_penalized(flaky) is True
    assert tracker.rank_urls([flaky, slow, unseen, fast]) == [fast, slow, unseen, flaky]

    # Recovery clears consecutive failures immediately
    tracker.record_success(flaky, 2_000_000, 1.0)
    assert tracker.is_penalized(flaky) is False

    # Persist & reload (verify symlink guard too)
    tracker.record_failure("https://dead.example.org/a.nc", hard=True)
    tracker.save()
    reloaded = HostHealthTracker(persist_path=stats_file)
    reloaded.load()
    assert reloaded.is_penalized("https://dead.example.org/b.nc") is True

    # Age > 24h resets penalties on reload while keeping throughput history
    data = json.loads(stats_file.read_text(encoding="utf-8"))
    data["hosts"]["dead.example.org"]["updated_at"] -= 90_000
    stats_file.write_text(json.dumps(data), encoding="utf-8")
    decayed = HostHealthTracker(persist_path=stats_file)
    decayed.load()
    assert decayed.is_penalized("https://dead.example.org/b.nc") is False

    # _host() strips creds, load() ignores corrupt/NaN entries, save() merges concurrently
    assert (
        HostHealthTracker._host("https://user:secret@mirror.uni.edu:8443/f.nc")
        == "mirror.uni.edu:8443"
    )
    data["hosts"]["bad.org"] = {"updated_at": "corrupt", "ewma_bps": "nan"}
    data["hosts"]["nan.org"] = {"updated_at": 1e12, "ewma_bps": float("nan")}
    stats_file.write_text(json.dumps(data, allow_nan=True), encoding="utf-8")
    t1 = HostHealthTracker(persist_path=stats_file)
    t1.load()
    t2 = HostHealthTracker(persist_path=stats_file)
    t2.load()
    t1.record_success("https://node-a.example.org/x.nc", 1000, 1.0)
    t2.record_success("https://node-b.example.org/x.nc", 2000, 1.0)
    t1.save()
    t2.save()
    merged = json.loads(stats_file.read_text(encoding="utf-8"))["hosts"]
    assert "node-a.example.org" in merged and "node-b.example.org" in merged


@pytest.mark.asyncio
async def test_lookup_solr_replicas_strict_integrity_and_empty200_failover() -> None:
    sha_ok = _sha256(b"payload")
    good_url = "https://replica.example.org/thredds/fileServer/a/tas_1850-1859.nc"
    tid_url = "https://tid-replica.example.org/thredds/fileServer/a/tas_1850-1859.nc"
    bad_url = "https://bad.example.org/thredds/fileServer/a/tas_1850-1859.nc"

    def handler(request: httpx.Request) -> httpx.Response:
        u = str(request.url)
        if "empty200.example.org" in u:
            return httpx.Response(200, json={"response": {"docs": []}})
        if "badjson.example.org" in u:
            return httpx.Response(200, json=["unexpected", "list"])
        return httpx.Response(
            200,
            json={
                "response": {
                    "docs": [
                        # Missing checksum when expected_sha is set -> rejected
                        {"title": "tas_1850-1859.nc", "url": [f"{bad_url}|nc|HTTPServer"]},
                        # Wrong title -> rejected
                        {
                            "title": "other_var.nc",
                            "checksum": [sha_ok],
                            "url": [f"{bad_url}|nc|HTTPServer"],
                        },
                        # MD5 checksum without tracking_id match -> rejected
                        {
                            "title": "tas_1850-1859.nc",
                            "checksum": ["deadbeef"],
                            "checksum_type": ["MD5"],
                            "url": [f"{bad_url}|nc|HTTPServer"],
                        },
                        # MD5 checksum WITH matching tracking_id -> accepted fallback
                        {
                            "title": "tas_1850-1859.nc",
                            "checksum": ["deadbeef"],
                            "checksum_type": ["MD5"],
                            "tracking_id": ["hdl:21.14100/abc"],
                            "url": [f"{tid_url}|application/netcdf|HTTPServer"],
                        },
                        # Exact SHA-256 match + unsafe URL rejected
                        {
                            "title": "tas_1850-1859.nc",
                            "checksum": [sha_ok],
                            "checksum_type": ["SHA256"],
                            "url": [
                                f"{good_url}|application/netcdf|HTTPServer",
                                "https://evil.org/has space.nc|nc|HTTPServer",
                                "https:///etc/passwd|nc|HTTPServer",
                            ],
                        },
                    ]
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        urls = await lookup_solr_replicas(
            "tas_1850-1859.nc",
            expected_sha256=sha_ok,
            expected_tracking_id="hdl:21.14100/abc",
            endpoints=(
                "https://empty200.example.org/esg-search/search",
                "https://badjson.example.org/esg-search/search",
                "https://solr.example.org/esg-search/search",
            ),
            http_client=client,
        )
    assert urls == [tid_url, good_url]


@pytest.mark.asyncio
async def test_downloader_cleanup_on_url_switch_and_independent_solr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    good_bytes = b"valid-unhashed-netcdf-content"
    saw_range_on_good = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal saw_range_on_good
        u = str(request.url)
        if u == "https://corrupt-node.example.org/f1.nc":
            # Sends short partial bytes (size mismatch vs expected 29) -> writes partial .part
            return httpx.Response(200, content=b"CORRUPT", headers={"Content-Length": "29"})
        if u.startswith("https://solr.mock.org/search"):
            return httpx.Response(
                200,
                json={
                    "response": {
                        "docs": [
                            {
                                "title": "f1.nc",
                                "tracking_id": ["hdl:21.14100/f1"],
                                "url": ["https://good.example.org/f1.nc|nc|HTTPServer"],
                            }
                        ]
                    }
                },
            )
        if u == "https://good.example.org/f1.nc":
            if "range" in {k.lower() for k in request.headers}:
                saw_range_on_good = True
            return httpx.Response(200, content=good_bytes)
        return httpx.Response(404)

    monkeypatch.setattr(
        "cmipget.sources.DEFAULT_SOLR_ENDPOINTS",
        ("https://solr.mock.org/search",),
    )
    q = Query(project="cmip6", variable_id=["tas"])
    ds = DatasetRecord(
        id="ds6",
        project="cmip6",
        files=[
            FileAsset(
                filename="f1.nc",
                href="https://corrupt-node.example.org/f1.nc",
                size_bytes=len(good_bytes),
                sha256=None,
                tracking_id="hdl:21.14100/f1",
            )
        ],
    )
    sr = SearchResult(query=q, total_matched=1, returned=1, datasets=[ds])
    plan = build_plan(q, sr, tmp_path)
    # Even with fallback_node_lookup=False, solr_fallback=True must still run!
    cfg = DownloadConfig(
        concurrency=1,
        max_retries=0,
        fallback_node_lookup=False,
        solr_fallback=True,
        persist_host_stats=False,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        # Unverified Solr lookup (neither sha256 nor tracking_id) must fail closed
        assert (
            await lookup_solr_replicas(
                "f1.nc", endpoints=("https://solr.mock.org/search",), http_client=client
            )
            == []
        )
        rep = await download_plan(plan, cfg, http_client=client)

    assert rep.downloaded == 1 and rep.failed == 0
    assert saw_range_on_good is False
    assert Path(rep.results[0].dest_path).read_bytes() == good_bytes


@pytest.mark.asyncio
async def test_mirror_and_url_security_boundaries_and_local_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert is_safe_http_url("https://") is False
    assert is_safe_http_url("http:///etc/passwd") is False
    assert is_safe_http_url("http://127.0.0.1/a.nc") is False
    assert is_safe_http_url("http://[::1]/a.nc") is False
    assert is_safe_http_url("http://169.254.169.254/latest/meta-data/") is False
    assert is_safe_http_url("http://10.0.0.5/a.nc") is False
    assert is_safe_http_url("https://localhost/a.nc") is False
    assert is_safe_http_url("https://host:99999/a.nc") is False
    assert is_safe_http_url("https://evil.com\\@ok.com/a.nc") is False
    assert is_safe_http_url("https://u:p@ok.com/a.nc") is False
    assert is_safe_http_url("http://127.0.0.1:8080/a.nc", allow_private=True) is True
    assert is_safe_http_url("https://esgf.nci.org.au/a.nc") is True

    # Host hijack & subpath boundary prevention + single slash normalization
    rule = parse_mirror_spec("https://esgf.org=>https://mirror.local/")
    out = expand_mirror_urls(
        [
            "https://esgf.org/thredds/a.nc",
            "https://esgf.org.evil.com/thredds/a.nc",
            "https://esgf.org@evil.com/thredds/a.nc",
        ],
        "CMIP7/a.nc?token=1",
        [rule, parse_mirror_spec("https://base.local")],
    )
    assert out[0] == "https://mirror.local/thredds/a.nc"
    assert "https://mirror.local.evil.com/thredds/a.nc" not in out
    assert not any("base.local" in u for u in out)  # rejected '?' in local_path

    # Explicit config_path/local_roots must fail fast if missing
    custom_toml = tmp_path / "custom.toml"
    custom_toml.write_text(
        '[[mirrors]]\nbase_url = "https://explicit-toml.example.org"\n', encoding="utf-8"
    )
    monkeypatch.setenv("CMIPGET_MIRRORS", "https://env.example.org")
    assert (
        load_mirror_rules(config_path=custom_toml)[0].base_url
        == "https://explicit-toml.example.org"
    )
    with pytest.raises(FileNotFoundError, match="Mirror config"):
        load_mirror_rules(config_path=tmp_path / "missing.toml")
    with pytest.raises(FileNotFoundError, match="Local root"):
        load_local_roots([str(tmp_path / "missing_pool")])
    with pytest.raises(ValueError, match="Empty mirror"):
        load_mirror_rules(["   "])

    # Shared local read-only pool reuse + download_plan + verify_manifest local_roots authorization
    pool = tmp_path / "hpc_pool"
    pool_file = pool / "cmip7" / "historical" / "tas" / "ModelA" / "tas_1850-1859.nc"
    pool_file.parent.mkdir(parents=True)
    content = b"pooled-data"
    pool_file.write_bytes(content)
    q = Query(project="cmip7", variable_id=["tas"])
    ds = DatasetRecord(
        id="ds1",
        project="cmip7",
        source_id="ModelA",
        experiment_id="historical",
        variable_id="tas",
        files=[
            FileAsset(
                filename="tas_1850-1859.nc",
                href="https://node.example.org/tas_1850-1859.nc",
                size_bytes=len(content),
                sha256=_sha256(content),
            )
        ],
    )
    out_dir = tmp_path / "out"
    plan = build_plan(
        q,
        SearchResult(query=q, total_matched=1, returned=1, datasets=[ds]),
        out_dir,
        local_roots=load_local_roots([str(pool)]),
    )
    assert plan.files_reused_local == 1 and plan.files_to_download == 0
    assert plan.files[0].status == "skip_local"
    rep = await download_plan(plan, DownloadConfig(persist_host_stats=False))
    assert rep.skipped == 1 and rep.failed == 0
    with pytest.raises(ValueError, match="local pool"):
        verify_manifest(out_dir)
    assert verify_manifest(out_dir, local_roots=[str(pool)]).ok == 1


# ---------------------------------------------------------------------------
# P1: XML/Redirect SSRF, daily prefixes, max_head_probes cap, Soft-404, STAC
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_prober_security_utf16_xml_redirect_daily_and_caps() -> None:
    prefix = "tas_day_ModelD_historical_r1i1p1f1_gn_"
    xml_ok = f"""<?xml version="1.0" encoding="UTF-8"?>
<catalog xmlns="http://www.unidata.ucar.edu/namespaces/thredds/InvCatalog/v1.0" version="1.2">
  <service name="all" serviceType="HTTPServer" base="/thredds/fileServer/" />
  <dataset name="{prefix}18500101-18501231.nc" urlPath="dir/{prefix}18500101-18501231.nc"/>
  <dataset name="{prefix}18510101-18511231.nc" urlPath="dir/{prefix}18510101-18511231.nc"/>
  <dataset name="{prefix}bad_traversal.nc" urlPath="../../../etc/passwd"/>
  <dataset name="{prefix}18520101-18521231.nc" urlPath="dir/{prefix}18520101-18521231.nc"/>
</catalog>"""

    def handler(request: httpx.Request) -> httpx.Response:
        u = str(request.url)
        if u.endswith("/catalog.xml"):
            return httpx.Response(200, text=xml_ok)
        if "18510101-18511231.nc" in u:
            # Cross-origin redirect must be blocked!
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/secret"})
        if "18520101-18521231.nc" in u:
            # 0-byte content-length rejected
            return httpx.Response(200, headers={"Content-Length": "0"})
        return httpx.Response(404)

    ds = DatasetRecord(
        id="ds-daily",
        project="cmip6",
        files=[
            FileAsset(
                filename=f"{prefix}18500101-18501231.nc",
                href=f"https://thredds.example.org/thredds/fileServer/dir/{prefix}18500101-18501231.nc",
                size_bytes=500,
            )
        ],
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as client:
        # max_head_probes=1 must stop after 1 probe and never append unverified 1852!
        assert await probe_thredds_catalog(ds, client, max_head_probes=1) == []
        assert await probe_thredds_catalog(ds, client, max_head_probes=10) == []

    # UTF-16 encoded XML entity attack must be blocked by Expat
    utf16_payload = (
        '<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE a [<!ENTITY x "hi">]><catalog/>'
    ).encode("utf-16")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=utf16_payload))
    ) as client_u16:
        assert await probe_thredds_catalog(ds, client_u16) == []

    # probe_time_gaps handles text/plain soft-404 and overlapping spans properly
    p_gap = "tas_mon_glb_g100_ModelO_historical_r1i1p1f1_"
    ds_overlap = DatasetRecord(
        id="ds-ov",
        project="cmip7",
        files=[
            FileAsset(
                filename=f"{p_gap}185001-186912.nc",
                href=f"https://plain.org/d/{p_gap}185001-186912.nc",
            ),
            FileAsset(
                filename=f"{p_gap}185501-186412.nc",
                href=f"https://plain.org/d/{p_gap}185501-186412.nc",
            ),
            FileAsset(
                filename=f"{p_gap}188001-188912.nc",
                href=f"https://plain.org/d/{p_gap}188001-188912.nc",
            ),
        ],
    )
    probed_urls: list[str] = []

    def ov_handler(request: httpx.Request) -> httpx.Response:
        probed_urls.append(str(request.url))
        return httpx.Response(200, text="Not found", headers={"Content-Type": "text/plain"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(ov_handler)) as c_ov:
        assert await probe_time_gaps(ds_overlap, c_ov, max_guesses=5) == []
    # Only the true gap 187001-187912 (not false 1865-1879) should be probed
    assert any("187001-187912" in u for u in probed_urls)
    assert not any("186501" in u for u in probed_urls)


@pytest.mark.asyncio
async def test_probe_missing_one_member_and_borrowed_complete_cell_measures_audit(
    tmp_path: Path,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        u = str(request.url)
        if request.url.path == "/collections/cmip7/items/ds-old":
            return httpx.Response(
                200,
                json={
                    "id": "ds-old",
                    "properties": {
                        "latest": False,
                        "retracted": False,
                        "cmip7:source_id": "M1",
                        "cmip7:experiment_id": "historical",
                        "cmip7:variable_id": "tos",
                    },
                    "assets": {},
                },
            )
        if request.url.path == "/collections/cmip7/items/ds-ret":
            return httpx.Response(
                200, json={"id": "ds-ret", "properties": {"retracted": True}, "assets": {}}
            )
        if request.url.path == "/collections/cmip7/items/ds-ok":
            return httpx.Response(
                200,
                json={
                    "id": "ds-ok",
                    "properties": {"latest": True, "retracted": False, "version": "20261001"},
                    "assets": {},
                },
            )
        if request.url.path == "/search":
            body = json.loads(request.content.decode("utf-8"))
            filt = json.dumps(body.get("filter") or {})
            if "areacello" in filt:
                return httpx.Response(
                    200,
                    json={
                        "numberMatched": 1,
                        "features": [
                            {
                                "id": "fx-areacello",
                                "properties": {
                                    "cmip7:source_id": "M1",
                                    "cmip7:variable_id": "areacello",
                                    "cmip7:frequency": "fx",
                                    "cmip7:realm": ["ocean"],
                                },
                                "assets": {
                                    "areacello_fx.nc": {
                                        "href": "https://discovery.west.esgf.io/files/areacello_fx.nc",
                                        "file:size": 500,
                                    }
                                },
                            }
                        ],
                    },
                )
            if "latest" in filt and "M1" in filt and "tos" in filt and "ds-old" not in u:
                return httpx.Response(
                    200,
                    json={
                        "numberMatched": 1,
                        "features": [
                            {
                                "id": "ds-new-v2",
                                "properties": {"version": "20261101", "latest": True},
                                "assets": {},
                            }
                        ],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "numberMatched": 3,
                    "features": [
                        {
                            "id": "m1-tos",
                            "properties": {
                                "cmip7:source_id": "M1",
                                "cmip7:experiment_id": "historical",
                                "cmip7:variable_id": "tos",
                                "cmip7:variant_label": "r1i1p1f1",
                                "cmip7:realm": ["ocean"],
                            },
                            "assets": {
                                "tos_m1.nc": {
                                    "href": "https://discovery.west.esgf.io/thredds/fileServer/d/tos_m1.nc",
                                    "file:size": 100,
                                },
                                "ref": {
                                    "href": "https://discovery.west.esgf.io/k.parq",
                                    "protocol": "kerchunk",
                                },
                            },
                        },
                        {
                            "id": "m1-tas",
                            "properties": {
                                "cmip7:source_id": "M1",
                                "cmip7:experiment_id": "historical",
                                "cmip7:variable_id": "tas",
                                "cmip7:variant_label": "r1i1p1f1",
                                "cmip7:realm": ["atmos"],
                            },
                            "assets": {},
                        },
                        {
                            # Incomplete M2 (has tas only, no tos) -> dropped by --complete!
                            "id": "m2-tas",
                            "properties": {
                                "cmip7:source_id": "M2",
                                "cmip7:experiment_id": "historical",
                                "cmip7:variable_id": "tas",
                                "cmip7:variant_label": "r1i1p1f1",
                            },
                            "assets": {},
                        },
                    ],
                },
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        stac = ESGFStacClient(node="west", http_client=client)
        q = Query(
            project="cmip7",
            experiment_id=["historical"],
            variable_id=["tos", "tas"],
            require_complete=True,
            with_cell_measures=True,
        )
        res = await stac.search(q)

    # M2 dropped; M1 kept + areacello attached; kerchunk_url captured
    assert {d.source_id for d in res.datasets} == {"M1"}
    assert any(d.variable_id == "areacello" for d in res.datasets)
    assert any("--complete" in n for n in res.notices)
    assert any("areacello" in n for n in res.notices)

    plan = build_plan(q, res, tmp_path)
    assert export_plan(plan, "opendap").strip() == (
        "https://discovery.west.esgf.io/thredds/dodsC/d/tos_m1.nc"
    )
    assert export_plan(plan, "kerchunk").strip() == "https://discovery.west.esgf.io/k.parq"

    # Also test standalone filter_complete_series is idempotent when ancillary datasets exist
    kept_c, c_notes = filter_complete_series(q, res.datasets)
    assert len(kept_c) >= 2 and c_notes == []

    # Verify partitioned --complete query fetches each experiment bucket independently
    seen_buckets: list[str] = []

    def part_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        ftext = json.dumps(body.get("filter") or {})
        seen_buckets.append(ftext)
        exp = "historical" if "historical" in ftext else "esm-hist"
        return httpx.Response(
            200,
            json={
                "numberMatched": 1,
                "features": [
                    {
                        "id": f"m1-{exp}-tos",
                        "properties": {
                            "cmip7:source_id": "M1",
                            "cmip7:experiment_id": exp,
                            "cmip7:variable_id": "tos",
                            "cmip7:variant_label": "r1i1p1f1",
                        },
                        "assets": {},
                    }
                ],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(part_handler)) as pclient:
        p_res = await ESGFStacClient(node="west", http_client=pclient).search(
            Query(
                project="cmip7",
                experiment_id=["historical", "esm-hist"],
                variable_id=["tos"],
                require_complete=True,
                one_member=True,
            )
        )
    assert len(seen_buckets) == 2 and {d.experiment_id for d in p_res.datasets} == {
        "historical",
        "esm-hist",
    }

    # Audit manifest test across current, retracted, superseded, unindexed, cloud_mirror
    mpath = tmp_path / "manifest.json"
    mpath.write_text(
        json.dumps(
            {
                "version": 1,
                "files": {
                    str(tmp_path / "ok.nc"): {
                        "filename": "ok.nc",
                        "project": "cmip7",
                        "dataset_id": "ds-ok",
                        "source": "stac",
                    },
                    str(tmp_path / "ret.nc"): {
                        "filename": "ret.nc",
                        "project": "cmip7",
                        "dataset_id": "ds-ret",
                        "source": "stac",
                    },
                    str(tmp_path / "old.nc"): {
                        "filename": "old.nc",
                        "project": "cmip7",
                        "dataset_id": "ds-old",
                        "source": "stac",
                    },
                    str(tmp_path / "g.nc"): {
                        "filename": "g.nc",
                        "project": "cmip7",
                        "dataset_id": "ds-g",
                        "source": "guessed",
                    },
                    str(tmp_path / "c.nc"): {
                        "filename": "c.nc",
                        "project": "cmip6",
                        "dataset_id": "gs://cmip6/x/",
                        "source": "cloud_zarr_gcs",
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        audit_rep = await ESGFStacClient(node="west", http_client=client).audit_manifest(tmp_path)
    by_name = {r.filename: r for r in audit_rep.results}
    assert by_name["ok.nc"].status == "current"
    assert by_name["ret.nc"].status == "retracted"
    assert by_name["old.nc"].status == "superseded"
    assert by_name["old.nc"].latest_dataset_id == "ds-new-v2"
    assert by_name["g.nc"].status == "unindexed"
    assert by_name["c.nc"].status == "cloud_mirror"


# ---------------------------------------------------------------------------
# P2 & Planner dedup: Cloud SSRF/corruption/Zarr v3 + skip_verified re-eval
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cloud_corrupt_cache_recovery_and_all_provider_error(tmp_path: Path) -> None:
    csv_text = (
        "activity_id,institution_id,source_id,experiment_id,member_id,table_id,variable_id,"
        "grid_label,zstore,dcpp_init_year,version\n"
        "CMIP,CCCma,CanESM5,historical,r1i1p1f1,Omon,tos,gn,"
        "gs://cmip6/ok/,,20190429\n"
        "CMIP,CCCma,CanESM5,historical,r1i1p1f1,Omon,tos,gn,"
        "gs://cmip6/ok::http://169.254.169.254/,,20200101\n"
    )
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb") as gz:
        gz.write(csv_text.encode("utf-8"))
    good_gz = buf.getvalue()

    def ok_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("accept-encoding") == "identity"
        return httpx.Response(200, content=good_gz)

    # Plant corrupt cache file -> search must recover cleanly instead of staying broken 24h!
    bad_cache = tmp_path / "pangeo-cmip6-gcs.csv.gz"
    bad_cache.write_bytes(b"not-valid-gzip")
    async with httpx.AsyncClient(transport=httpx.MockTransport(ok_handler)) as client:
        cloud = CloudCatalogClient(cache_dir=tmp_path, ttl_seconds=3600, http_client=client)
        res = await cloud.search(Query(project="cmip6", variable_id=["tos"]), provider="gcs")
    assert res.total_matched == 1 and res.stores[0].zstore == "gs://cmip6/ok/"

    # All requested providers failing raises RuntimeError
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(503))
    ) as err_client:
        cloud_err = CloudCatalogClient(cache_dir=tmp_path / "e", http_client=err_client)
        with pytest.raises(RuntimeError, match="Failed to query"):
            await cloud_err.search(Query(project="cmip6"), provider="gcs", refresh=True)


def test_materialize_cloud_store_zarr_v3_proxy_encoding_and_missing_deps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = CloudStoreRecord(
        provider="gcs",
        source_id="CanESM5",
        experiment_id="historical",
        member_id="r1i1p1f1",
        table_id="Omon",
        variable_id="tos",
        grid_label="gn",
        version="20190429",
        zstore="gs://cmip6/CMIP6/CMIP/CCCma/CanESM5/historical/r1i1p1f1/Omon/tos/gn/v20190429/",
        https_url="https://storage.googleapis.com/cmip6/x",
    )

    with pytest.raises(ValueError, match="Unsafe or invalid"):
        validate_zstore("gs://cmip6/x::http://169.254.169.254/", "gcs")

    # Happy path with fake Zarr v3-style xarray/cftime/h5netcdf modules (direct open_zarr URL!)
    recorded: dict[str, object] = {}

    class _FakeTimeCoord:
        def __init__(self, years: list[int]) -> None:
            self.dt = types.SimpleNamespace(year=years)

    class _FakeVar:
        def __init__(self) -> None:
            self.encoding = {
                "chunks": (12, 10, 10),
                "compressor": "blosc",
                "compressors": ("zstd",),
                "shards": (24, 10, 10),
                "serializer": "bytes",
                "dtype": "float32",
            }

    class _FakeDS:
        def __init__(self, years: list[int], *, is_root: bool = True) -> None:
            self._years = years
            self._is_root = is_root
            self.coords = {"time": _FakeTimeCoord(years)}
            self.sizes = {"time": len(years)}
            self.variables = {"tos": _FakeVar()}

        def sel(self, *, time):
            kept = [y for y, keep in zip(self._years, time, strict=True) if keep]
            return _FakeDS(kept, is_root=False)

        def __getitem__(self, key: str):
            return self.coords[key]

        def to_netcdf(self, path, engine=None):
            recorded["engine"] = engine
            recorded["remaining_keys"] = sorted(self.variables["tos"].encoding)
            Path(path).write_bytes(b"exported-nc-payload")

        def close(self) -> None:
            if self._is_root:
                recorded["closed"] = True

    class _YearMask(list):
        def __ge__(self, other: int):
            return _YearMask([x >= other for x in self])

        def __le__(self, other: int):
            return _YearMask([x <= other for x in self])

        def __and__(self, other: list[bool]):
            return [a and b for a, b in zip(self, other, strict=True)]

    class _FakeTimeWrap:
        def __init__(self, years: list[int]) -> None:
            self.dt = types.SimpleNamespace(year=_YearMask(years))

    fake_xr = types.ModuleType("xarray")

    def fake_open_zarr(zstore_url, *, consolidated=None, storage_options=None):
        recorded["zstore_url"] = zstore_url
        recorded["consolidated"] = consolidated
        recorded["storage_options"] = storage_options
        ds = _FakeDS([2000, 2005])
        ds.coords["time"] = _FakeTimeWrap([2000, 2005])
        return ds

    fake_xr.open_zarr = fake_open_zarr  # type: ignore[attr-defined]
    fake_mods = {
        k: types.ModuleType(k) for k in ("cftime", "fsspec", "h5netcdf", "zarr", "gcsfs", "s3fs")
    }
    fake_mods["xarray"] = fake_xr

    with monkeypatch.context() as mp:
        for k, mod in fake_mods.items():
            mp.setitem(sys.modules, k, mod)
        out = materialize_cloud_store(
            store, tmp_path, years="2005-2005", proxy="http://127.0.0.1:7890"
        )
        assert recorded["zstore_url"] == store.zstore
        assert recorded["storage_options"] == {
            "token": "anon",
            "session_kwargs": {"proxy": "http://127.0.0.1:7890"},
        }
        assert recorded["engine"] == "h5netcdf"
        assert recorded["remaining_keys"] == ["dtype"]
        assert recorded["closed"] is True
        assert Path(out["dest_path"]).is_file()

        with pytest.raises(ValueError, match="No timesteps matched"):
            materialize_cloud_store(store, tmp_path, years="2099-2100")

    # Missing extras test cleanly scoped
    real_import = builtins.__import__

    def fake_import(name: str, *args, **kwargs):
        if name in ("xarray", "zarr", "fsspec", "h5netcdf", "cftime", "gcsfs", "s3fs"):
            raise ImportError("missing optional cloud dep")
        return real_import(name, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(builtins, "__import__", fake_import)
        with pytest.raises(CloudUnavailableError, match="cmipget\\[cloud\\]"):
            materialize_cloud_store(store, tmp_path)


def test_build_plan_dedup_reevaluates_corrupt_skip_and_verify_relative_paths(
    tmp_path: Path,
) -> None:
    good = b"good-bytes"
    corrupt = b"bad!-bytes"  # Same byte length as good!
    assert len(good) == len(corrupt)
    dest = tmp_path / "cmip7" / "historical" / "tas" / "M" / "f.nc"
    dest.parent.mkdir(parents=True)
    dest.write_bytes(corrupt)

    q = Query(project="cmip7", variable_id=["tas"])
    # Asset 1 has no sha256 -> initially looks like skip_verified by size match;
    # Asset 2 backfills sha256 -> build_plan MUST re-verify and flip back to "download"!
    ds1 = DatasetRecord(
        id="p1",
        project="cmip7",
        source_id="M",
        experiment_id="historical",
        variable_id="tas",
        files=[
            FileAsset(filename="f.nc", href="https://p.org/f.nc", size_bytes=len(good), sha256=None)
        ],
    )
    ds2 = ds1.model_copy(
        update={
            "id": "s1",
            "files": [
                FileAsset(
                    filename="f.nc",
                    href="https://s.org/f.nc",
                    size_bytes=len(good),
                    sha256=_sha256(good),
                    source="stac",
                )
            ],
        }
    )
    plan = build_plan(
        q,
        SearchResult(query=q, total_matched=2, returned=2, datasets=[ds1, ds2]),
        tmp_path,
    )
    assert len(plan.files) == 1
    assert plan.files[0].status == "download" and plan.files_to_download == 1

    # Relative path resolution & symlink containment in verify_manifest
    store = CloudStoreRecord(
        provider="aws",
        source_id="CanESM5",
        experiment_id="historical",
        member_id="r1i1p1f1",
        table_id="Omon",
        variable_id="tos",
        grid_label="gn",
        zstore="s3://cmip6-pds/a/",
        https_url="https://cmip6-pds.s3.amazonaws.com/a/",
    )
    nc = tmp_path / "tos.nc"
    nc.write_bytes(b"ok")
    mpath = write_cloud_manifest_entry(
        tmp_path,
        store=store,
        dest=nc,
        size_bytes=2,
        sha256=_sha256(b"ok"),
        source="cloud_zarr_aws",
        note="cloud mirror",
    )
    # Relative manifest entry resolves against manifest root, not CWD
    rel_data = json.loads(mpath.read_text(encoding="utf-8"))
    assert "tos.nc" in rel_data["files"]
    ver = verify_manifest(mpath)
    assert ver.ok == 1 and os.path.basename(ver.results[0].dest_path) == "tos.nc"


@pytest.mark.asyncio
async def test_complete_one_member_group_limit_cell_measures_and_audit_edge_cases(
    tmp_path: Path,
) -> None:
    from cmipget.stac import parse_stac_feature

    # Asset key with traversal path is rejected
    bad_rec = parse_stac_feature(
        {
            "id": "bad-key",
            "properties": {},
            "assets": {"../../evil.nc": {"href": "https://example.org/a.nc"}},
        },
        "cmip7",
        "west",
    )
    assert bad_rec.files == []

    # 302 cross-origin redirect on STAC search is rejected
    def xorig_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(xorig_handler)) as xclient:
        with pytest.raises(RuntimeError, match="redirect"):
            await ESGFStacClient(node="west", http_client=xclient).search(Query(project="cmip7"))

    # --complete + --one-member keeps one consistent variant per model and --limit preserves groups;
    # --with-cell-measures fetches both atmos and ocean fields without false ambiguity warnings.
    def stac_handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if p == "/collections/cmip7/items/ds-ok":
            return httpx.Response(
                200,
                json={
                    "id": "ds-ok",
                    "properties": {"latest": True, "retracted": False},
                    "assets": {},
                },
            )
        if p != "/search":
            return httpx.Response(404)
        body = json.loads(request.content.decode("utf-8"))
        ftext = json.dumps(body.get("filter") or {})
        if "areacella" in ftext:
            return httpx.Response(
                200,
                json={
                    "numberMatched": 1,
                    "features": [
                        {
                            "id": "fx-areacella",
                            "properties": {
                                "cmip7:source_id": "M1",
                                "cmip7:variable_id": "areacella",
                                "cmip7:frequency": "fx",
                                "cmip7:realm": ["atmos"],
                                "cmip7:variant_label": "r99i1p1f1",
                                "cmip7:grid_label": "gn",
                            },
                            "assets": {
                                "areacella_fx.nc": {
                                    "href": "https://discovery.west.esgf.io/a.nc",
                                    "file:size": 10,
                                }
                            },
                        }
                    ],
                },
            )
        if "areacello" in ftext:
            return httpx.Response(
                200,
                json={
                    "numberMatched": 1,
                    "features": [
                        {
                            "id": "fx-areacello",
                            "properties": {
                                "cmip7:source_id": "M1",
                                "cmip7:variable_id": "areacello",
                                "cmip7:frequency": "fx",
                                "cmip7:realm": ["ocean"],
                                "cmip7:variant_label": "r88i1p1f1",
                                "cmip7:grid_label": "gn",
                            },
                            "assets": {
                                "areacello_fx.nc": {
                                    "href": "https://discovery.west.esgf.io/o.nc",
                                    "file:size": 10,
                                }
                            },
                        }
                    ],
                },
            )
        if "sftlf" in ftext or "sftof" in ftext:
            return httpx.Response(200, json={"numberMatched": 0, "features": []})

        def mk_feat(src: str, exp: str, var: str, rlzn: str, suffix: str) -> dict:
            return {
                "id": f"{src}-{exp}-{var}-{rlzn}-{suffix}",
                "properties": {
                    "cmip7:source_id": src,
                    "cmip7:experiment_id": exp,
                    "cmip7:variable_id": var,
                    "cmip7:variant_label": rlzn,
                    "cmip7:grid_label": "gn",
                    "cmip7:variable_branding_suffix": suffix,
                    "cmip7:realm": ["ocean" if var == "tos" else "atmos"],
                },
                "assets": {},
            }

        exp = "historical" if "historical" in ftext else "esm-hist"
        var = "tas" if '"tas"' in ftext else "tos"
        feats = [
            mk_feat("M1", exp, var, "r1i1p1f1", "s1"),
            mk_feat("M1", exp, var, "r2i1p1f1", "s1"),
            mk_feat("M2", exp, var, "r1i1p1f1", "s1"),
        ]
        if exp == "esm-hist":
            feats.append(mk_feat("M1", exp, var, "r2i1p1f1", "extra"))
        return httpx.Response(200, json={"numberMatched": len(feats), "features": feats})

    async with httpx.AsyncClient(transport=httpx.MockTransport(stac_handler)) as hc:
        stac = ESGFStacClient(node="west", http_client=hc)
        res = await stac.search(
            Query(
                project="cmip7",
                experiment_id=["historical", "esm-hist"],
                variable_id=["tas", "tos"],
                require_complete=True,
                one_member=True,
                with_cell_measures=True,
                limit=5,  # M1 group (4) + M2 group (4) > 5 -> must align at 4!
            )
        )
    prim = [d for d in res.datasets if d.variable_id in ("tas", "tos")]
    anc = [d for d in res.datasets if d.variable_id in ("areacella", "areacello")]
    assert len(prim) == 4 and {d.source_id for d in prim} == {"M1"}
    assert {d.variant_label for d in prim} == {"r1i1p1f1"}
    assert {d.variable_id for d in anc} == {"areacella", "areacello"}
    assert all(w.field != "variant_label" for w in res.warnings)

    # audit_manifest: missing project/dataset_id, "..", and cloud_mirror count conservation
    mpath = tmp_path / "audit_manifest.json"
    mpath.write_text(
        json.dumps(
            {
                "version": 1,
                "files": {
                    "ok.nc": {"filename": "ok.nc", "project": "cmip7", "dataset_id": "ds-ok"},
                    "missing.nc": {"filename": "missing.nc", "project": None, "dataset_id": None},
                    "dotdot.nc": {"filename": "dotdot.nc", "project": "cmip7", "dataset_id": ".."},
                    "cloud.nc": {
                        "filename": "cloud.nc",
                        "project": "cmip6",
                        "dataset_id": "gs://cmip6/x/",
                        "source": "cloud_zarr_gcs",
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(stac_handler)) as hc2:
        rep = await ESGFStacClient(node="west", http_client=hc2).audit_manifest(mpath)
    assert rep.total == 4
    assert rep.current == 1 and rep.cloud_mirror == 1 and rep.errors == 2
    assert (
        rep.current + rep.retracted + rep.superseded + rep.unindexed + rep.cloud_mirror + rep.errors
        == rep.total
    )


@pytest.mark.asyncio
async def test_cmip6_solr_joint_discovery_merge_and_stac_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sha_stac, sha_awi = _sha256(b"stac"), _sha256(b"awi")
    sha_bad = _sha256(b"conflict")
    awi_fn = "tos_Oday_AWI-CM-1-1-MR_historical_r1i1p1f1_gn_18500101-18501231.nc"
    can_fn = "tos_Oday_CanESM5_historical_r1i1p1f1_gn_18500101-18501231.nc"
    stac_id = "CMIP6.CMIP.CCCma.CanESM5.historical.r1i1p1f1.Oday.tos.gn.v20190429"
    awi_id = "CMIP6.CMIP.AWI.AWI-CM-1-1-MR.historical.r1i1p1f1.Oday.tos.gn.v20181218"
    stac_down = False

    def handler(request: httpx.Request) -> httpx.Response:
        u = str(request.url)
        if "/search" in u and "esgf.io" in u:
            if stac_down:
                return httpx.Response(503)
            return httpx.Response(
                200,
                json={
                    "numberMatched": 1,
                    "features": [
                        {
                            "id": stac_id,
                            "properties": {
                                "cmip6:source_id": "CanESM5",
                                "cmip6:experiment_id": "historical",
                                "cmip6:variable_id": "tos",
                                "cmip6:table_id": "Oday",
                                "cmip6:variant_label": "r1i1p1f1",
                                "cmip6:grid_label": "gn",
                                "version": "v20190429",
                            },
                            "assets": {
                                can_fn: {
                                    "href": f"https://stac.example.org/{can_fn}",
                                    "file:size": 100,
                                    "file:checksum": f"1220{sha_stac}",
                                }
                            },
                        }
                    ],
                },
            )
        if u.startswith("https://solr.mock.org/esg-search/search"):
            return httpx.Response(
                200,
                json={
                    "response": {
                        "numFound": 3,
                        "docs": [
                            {
                                "title": [awi_fn],
                                "dataset_id": [f"{awi_id}|esgf3.dkrz.de"],
                                "source_id": ["AWI-CM-1-1-MR"],
                                "experiment_id": ["historical"],
                                "variable_id": ["tos"],
                                "table_id": ["Oday"],
                                "variant_label": ["r1i1p1f1"],
                                "grid_label": ["gn"],
                                "version": ["1"],
                                "size": [200],
                                "checksum": [sha_awi],
                                "checksum_type": ["SHA256"],
                                "url": [
                                    f"https://esgf3.dkrz.de/thredds/fileServer/CMIP6/CMIP6/{awi_fn}|nc|HTTPServer",
                                    f"http://esgf3.dkrz.de/thredds/fileServer/cmip6/{awi_fn}|nc|HTTPServer",
                                ],
                            },
                            {
                                "title": [can_fn],
                                "dataset_id": [f"{stac_id}|rep"],
                                "source_id": ["CanESM5"],
                                "experiment_id": ["historical"],
                                "variable_id": ["tos"],
                                "table_id": ["Oday"],
                                "variant_label": ["r1i1p1f1"],
                                "grid_label": ["gn"],
                                "version": ["20190429"],
                                "checksum": [sha_stac],
                                "checksum_type": ["SHA256"],
                                "url": [f"https://solr-rep.example.org/{can_fn}|nc|HTTPServer"],
                            },
                            {
                                "title": [can_fn],
                                "dataset_id": [f"{stac_id}|bad"],
                                "source_id": ["CanESM5"],
                                "checksum": [sha_bad],
                                "checksum_type": ["SHA256"],
                                "url": [f"https://conflict.example.org/{can_fn}|nc|HTTPServer"],
                            },
                        ],
                    }
                },
            )
        return httpx.Response(404)

    monkeypatch.setattr(
        "cmipget.sources.DEFAULT_SOLR_ENDPOINTS", ("https://solr.mock.org/esg-search/search",)
    )
    q = Query(project="cmip6", variable_id=["tos"], table_id=["Oday"], solr_search=True)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as hc:
        res = await ESGFStacClient(node="west", http_client=hc).search(q)
        assert res.returned == 2 and res.discovery_nodes == ["west", "solr"]
        by_m = {d.source_id: d for d in res.datasets}
        can_alts = by_m["CanESM5"].files[0].alternate_urls
        assert f"https://solr-rep.example.org/{can_fn}" in can_alts
        assert f"https://conflict.example.org/{can_fn}" not in can_alts
        assert by_m["AWI-CM-1-1-MR"].version == "v20181218"
        awi_f = by_m["AWI-CM-1-1-MR"].files[0]
        assert awi_f.source == "solr" and awi_f.sha256 == sha_awi
        assert awi_f.href == f"https://esgf3.dkrz.de/thredds/fileServer/cmip6/{awi_fn}"

        stac_down = True
        res_fallback = await ESGFStacClient(http_client=hc).search(q)
        assert res_fallback.returned == 2 and res_fallback.discovery_nodes == ["solr"]


def test_sanitize_download_urls_and_adopt_directory(tmp_path: Path) -> None:
    from cmipget.planner import adopt_directory
    from cmipget.sources import sanitize_download_urls

    https_u = "https://esgf.example.org/thredds/fileServer/cmip6/CMIP6/a.nc"
    http_u = "http://esgf.example.org/thredds/fileServer/cmip6/CMIP6/a.nc"
    cleaned, reasons = sanitize_download_urls(
        [
            "https://esgf.example.org/thredds/fileServer/CMIP6/CMIP6/a.nc",
            "https://esgf.example.org/thredds/fileServer/cmip7/CMIP7/a.nc",
            "https://esgf.example.org/thredds/fileServer/cmip6/CMIP6/CMIP/a.nc",
            "https://esgf.example.org/thredds/fileServer/cmip6/dir/",
            http_u,
            "http://127.0.0.1:8080/a.nc",
            "http://10.0.0.5/a.nc",
            "ftp://bad.org/a.nc",
        ],
        filename="a.nc",
        allow_private=True,
    )
    assert {"duplicate_project_path", "directory_url", "unsafe_url"} <= set(reasons)
    assert "https://esgf.example.org/thredds/fileServer/cmip6/CMIP6/CMIP/a.nc" in cleaned
    assert cleaned.index(https_u) < cleaned.index(http_u)
    assert "http://127.0.0.1:8080/a.nc" in cleaned and "http://10.0.0.5/a.nc" in cleaned

    out = tmp_path / "adopt"
    f_have = "tos_Oday_AWI-CM-1-1-MR_historical_r1i1p1f1_gn_18500101-18501231.nc"
    f_miss = "tos_Oday_MPI-ESM1-2-HR_historical_r1i1p1f1_gn_18500101-18501231.nc"
    have_p = out / "cmip6" / "historical" / "tos" / "AWI-CM-1-1-MR" / f_have
    have_p.parent.mkdir(parents=True)
    have_p.write_bytes(b"nc-bytes")
    (out / "extra.nc").write_bytes(b"extra")
    (out / "partial.nc.part").write_bytes(b"tmp")
    (out / "link.nc").symlink_to(have_p)

    urls_txt = tmp_path / "urls.txt"
    urls_txt.write_text(
        "\n".join(
            [
                f"http://esgf.example.org/cmip6/{f_have}",
                f"https://esgf.example.org/CMIP6/CMIP6/{f_miss}",
                f"https://esgf.example.org/cmip6/{f_miss}",
                f"  out={f_miss}",
                f"  checksum=sha-256={'a' * 64}",
                "https://esgf.example.org/dir/",
            ]
        ),
        encoding="utf-8",
    )
    plan = adopt_directory(out, urls_file=urls_txt, compute_checksums=True)
    assert plan.files_skipped == 2 and plan.files_to_download == 1
    by_name = {f.filename: f for f in plan.files}
    assert by_name[f_have].status == "skip_verified"
    assert by_name[f_have].sha256 == _sha256(b"nc-bytes")
    assert by_name[f_miss].urls == [f"https://esgf.example.org/cmip6/{f_miss}"]
    assert "partial.nc.part" not in by_name and "link.nc" not in by_name
    assert verify_manifest(out).ok == 2


async def test_cmip6_empty_stac_and_solr_audit(tmp_path, monkeypatch):
    series = "CMIP6.CMIP.CSIRO-ARCCSS.ACCESS-CM2.historical.r1i1p1f1.Amon.tas.gn"
    dataset = series + ".v20191108"
    sha = "a" * 64
    calls = []
    stac_status = 404
    props = {"retracted": True}
    doc = {
        "title": "tas.nc",
        "dataset_id": dataset + "|nci",
        "source_id": "ACCESS-CM2",
        "variable_id": "tas",
        "checksum": sha,
        "url": ["https://example.org/tas.nc|nc|HTTPServer"],
    }

    def handler(req):
        if req.url.host == "solr.example.org":
            calls.append(req.url.params)
            return httpx.Response(200, json={"response": {"docs": [doc]}})
        if req.url.path.endswith("/search"):
            return httpx.Response(200, json={"features": [], "numberMatched": 0})
        return httpx.Response(stac_status, json={"properties": props})

    monkeypatch.setattr("cmipget.sources.DEFAULT_SOLR_ENDPOINTS", ("https://solr.example.org/",))
    meta = dict(project="cmip6", source="solr", dataset_id=dataset, filename="tas.nc", sha256=sha)
    files = {
        "tas.nc": meta,
        "copy/tas.nc": {**meta, "sha256": "b" * 64},
        "other.nc": {**meta, "filename": "other.nc"},
    }
    (tmp_path / "manifest.json").write_text(json.dumps({"files": files}))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as hc:
        client = ESGFStacClient(node="west", http_client=hc)
        result = await client.search(
            Query(project="cmip6", source_id=["ACCESS-CM2"], variable_id=["tas"])
        )
        assert result.discovery_nodes == ["west", "solr"] and result.datasets[0].id == dataset
        audit = await client.audit_manifest(tmp_path)
        assert len(calls) == 2 and calls[-1]["grid_label"] == "gn"
        assert calls[-1]["latest"] == "true" and calls[-1]["retracted"] == "false"
        assert [r.status for r in audit.results] == ["current", "error", "error"]
        assert audit.results[0].latest_version == "v20191108"
        doc["retracted"] = True
        assert (await client.audit_manifest(tmp_path)).current == 0
        del doc["retracted"]
        doc["dataset_id"] = series + ".v20240101"
        assert (await client.audit_manifest(tmp_path)).superseded == 3
        doc["dataset_id"] = series + ".v20100101"
        assert (await client.audit_manifest(tmp_path)).errors == 3
        doc["dataset_id"] = dataset.replace(".gn.", ".gr.")
        assert (await client.audit_manifest(tmp_path)).results[0].status == "not_found"
        stac_status = 200
        assert (await client.audit_manifest(tmp_path)).retracted == 3
        assert len(calls) == 6
        props.clear()
        doc["dataset_id"] = dataset
        assert (await client.audit_manifest(tmp_path)).current == 1
        assert len(calls) == 7
