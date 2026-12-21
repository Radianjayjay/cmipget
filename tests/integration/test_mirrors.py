from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from cmipget.core.security import is_safe_http_url
from cmipget.discovery.solr import lookup_solr_replicas
from cmipget.models import (
    DatasetRecord,
    DownloadConfig,
    FileAsset,
    Query,
    SearchResult,
)
from cmipget.planning.planner import build_plan
from cmipget.transfer.health import HostHealthTracker
from cmipget.transfer.mirrors import (
    expand_mirror_urls,
    load_local_roots,
    load_mirror_rules,
    parse_mirror_spec,
)
from cmipget.transfer.scheduler import download_plan
from cmipget.validation.verify import verify_manifest
from tests.fixtures.payloads import _sha256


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
        "cmipget.discovery.solr.DEFAULT_SOLR_ENDPOINTS",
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
