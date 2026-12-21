import json

import httpx

from cmipget import (
    Query,
)


async def test_replica_request_cache_and_identity():
    from cmipget.discovery.stac import ESGFStacClient

    requests = []

    def handler(req):
        requests.append(req.url)
        return httpx.Response(
            200,
            json={
                "id": "ds",
                "properties": {},
                "assets": {
                    "a.nc": {"href": "https://test.example.org/a.nc", "file:size": 7},
                    "b.nc": {"href": "https://test.example.org/b.nc", "file:size": 8},
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        stac = ESGFStacClient(http_client=client, node="west")
        assert await stac.lookup_replica_urls("cmip6", "ds", "a.nc", expected_size=7)
        assert not await stac.lookup_replica_urls("cmip6", "ds", "b.nc", expected_size=7)
        assert len(requests) == 1


async def test_discovery_zero_second_endpoint_and_health():
    from cmipget.discovery.stac import ESGFStacClient

    def handler(req):
        if "west" in req.url.host:
            return httpx.Response(200, json={"features": [], "numberMatched": 0})
        return httpx.Response(200, json={"features": [{"id": "east-hit"}], "numberMatched": 1})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        stac = ESGFStacClient(http_client=http)
        features, count, node = await stac._fetch_raw_features("cmip6", Query(project="cmip6"), 2)
        assert node == "east" and count == 1 and features[0]["id"] == "east-hit"
        assert len(stac.discovery_health) == 2
        assert all(stat == {"ok": 1, "failed": 0} for stat in stac.discovery_health.values())


async def test_route_and_doctor_range_validation():
    from cmipget.transfer.health import HostHealthTracker
    from cmipget.validation.diagnostics import probe

    fast = "https://a.example/sample.nc"
    slow = "https://b.example/sample.nc"
    tracker = HostHealthTracker()
    tracker.record_success(fast, 1000, 1)
    tracker.record_success(slow, 100, 1)
    assert tracker.evaluate([slow, fast])[0]["host"] == "a.example"
    tracker.record_failure(fast, hard=True)
    assert tracker.evaluate([fast, slow])[0]["host"] == "b.example"

    def handler(req):
        assert req.headers["range"] == "bytes=0-0"
        return httpx.Response(206, headers={"Content-Range": "bytes 0-0/123"}, content=b"x")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert (await probe(client, fast, "data", 123))["ok"]
        assert (await probe(client, fast, "data", 321))["error"] == "size_mismatch"


async def test_unknown_latest_is_inconclusive(tmp_path):
    from cmipget.discovery.stac import ESGFStacClient

    def handler(req):
        return httpx.Response(200, json={"id": "ds", "properties": {"version": "v1"}, "assets": {}})

    files = {"0.nc": {"dataset_id": "ds", "project": "cmip7"}}
    (tmp_path / "manifest.json").write_text(json.dumps({"files": files}))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as hc:
        audit = await ESGFStacClient(node="west", http_client=hc).audit_manifest(tmp_path)
    assert audit.errors == 1 and audit.superseded == 0
