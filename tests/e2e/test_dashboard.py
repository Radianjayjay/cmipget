import httpx

from tests.fixtures.plans import plan


def test_dashboard_access(tmp_path, monkeypatch):
    import threading

    from cmipget.web.server import dashboard_server

    with dashboard_server(tmp_path, 0, "testkey") as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with httpx.Client(
                base_url=f"http://127.0.0.1:{server.server_port}", trust_env=False
            ) as c:
                assert c.get("/state").status_code == 403
                assert c.post("/control").status_code == 403
                assert c.post("/workspace", json={"action": "settings"}).status_code == 403
                c.headers["X-Cmipget-Key"] = "testkey"
                assert c.get("/state", headers={"Origin": "https://example.com"}).status_code == 403
                assert c.get("/state").json()["jobs"] == []
                assert "function review()" in c.get("/center.js").text
                root_resp = c.get("/")
                assert "center.css" in root_resp.text
                csp = root_resp.headers["content-security-policy"]
                assert "script-src 'self'" in csp
                assert "base-uri 'none'" in csp and "form-action 'none'" in csp
                assert ".field-summary" in c.get("/center.css").text
                assert c.get("/static/index.html", headers={"X-Cmipget-Key": ""}).status_code == 403

                def post(action, **args):
                    return c.post("/workspace", json={"action": action, **args})

                free = iter([2048, 1024])
                with monkeypatch.context() as patch:
                    patch.setattr("cmipget.web.api._free_disk_bytes", lambda path: next(free))
                    assert post("space").json()["free_bytes"] == 2048
                    assert post("space").json()["free_bytes"] == 1024

                assert post("settings", values={"validate_cmd": "unsafe"}).status_code == 400
                assert post("settings", values={"concurrency": 0}).status_code == 400
                assert (
                    post("settings", values={"concurrency": 2}).json()["values"]["concurrency"] == 2
                )
                settings = post("settings").json()
                assert settings["values"]["concurrency"] == 2
                assert settings["free_bytes"] > 0
                assert post("verify", job="../escape").status_code == 400
                assert post("plan", query={"output_dir": "../escape"}).status_code == 400
                assert post("approve", plan_id="a" * 64).status_code == 400
                p = plan(tmp_path)
                p.exceeds_limit = True
                p.max_total_gb = 10.0
                monkeypatch.setattr("cmipget.client.CMIPClient.plan_sync", lambda *a, **kw: p)
                query = {"project": "cmip6", "variable_id": "tas", "experiment_id": "historical"}
                result = post("plan", query=query).json()
                assert result["stage"] == "review" and "urls" not in result["plan"]["files"][0]
                key = result["plan_id"]
                assert post("run", plan_id=key).status_code == 400
                blocked = post("approve", plan_id=key, confirm_large="true")
                assert blocked.status_code == 400
                assert p.confirmation_reason() in blocked.json()["error"]
                assert post("approve", plan_id=key, confirm_large=True).json()["approved"]
                assert post("inspect", plan_id=key).json()["stage"] == "approved"
                from types import SimpleNamespace

                monkeypatch.setattr(
                    "cmipget.operations.start_job", lambda *a, **kw: SimpleNamespace(job_id="abc")
                )
                assert post("run", plan_id=key).json()["job_id"] == "abc"
                assert post("run", plan_id=key).status_code == 400
                assert post("approve", plan_id=key, confirm_large=True).status_code == 400
                (tmp_path / "manifest.json").write_text('{"files":{}}')
                monkeypatch.setattr(
                    "cmipget.web.api.get_job",
                    lambda i: SimpleNamespace(
                        output_dir=tmp_path, authorization={"approved_id": key}
                    ),
                )
                assert not post("report", job="abc").json()["data"]["summary"].get("matrix")
                scoped = post("report", job="abc", scope="plan").json()
                assert scoped["data"]["summary"]["matrix"][0]["missing"] == 1
                assert post("report", scope="plan").status_code == 400
                monkeypatch.setattr(
                    "cmipget.web.api.get_job",
                    lambda i: SimpleNamespace(output_dir=tmp_path.parent),
                )
                assert post("science", job="outside").status_code == 400
                assert c.get("/state", headers={"Host": "bad.test"}).status_code == 403
        finally:
            server.shutdown()
            thread.join()
