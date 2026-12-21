from __future__ import annotations

from pathlib import Path

import pytest

from cmipget import CMIPClient, DownloadConfig, Query, build_plan

pytestmark = pytest.mark.live


@pytest.mark.asyncio
async def test_live_cmip7_and_cmip6_search_and_download(tmp_path: Path) -> None:
    async with CMIPClient(timeout=30.0) as client:
        fac7 = await client.facets("cmip7", fields=["source_id"], query=Query(variable_id=["tas"]))
        assert len(fac7.facets["source_id"]) >= 1

        # Prefer ACCESS-ESM1-6 (~6.7 MB single monthly historical tas file)
        q7 = Query(
            project="cmip7",
            source_id=["ACCESS-ESM1-6"],
            experiment_id=["historical"],
            variable_id=["tas"],
            frequency=["mon"],
            branding_suffix=["tavg-h2m-hxy-u"],
            one_member=True,
            limit=5,
        )
        sr7 = await client.search(q7)
        if sr7.total_matched == 0 or not sr7.datasets[0].files:
            q7 = Query(
                project="cmip7",
                source_id=["CanESM5-1"],
                experiment_id=["historical"],
                variable_id=["tas"],
                frequency=["mon"],
                branding_suffix=["tavg-h2m-hxy-u"],
                one_member=True,
                limit=5,
            )
            sr7 = await client.search(q7)

        assert sr7.total_matched >= 1 and sr7.datasets[0].files

        # Keep only the smallest file in the dataset for fast live E2E verification
        ds_small = sr7.datasets[0].model_copy(
            update={"files": [min(sr7.datasets[0].files, key=lambda f: f.size_bytes or 10**12)]}
        )
        sr_one = sr7.model_copy(update={"datasets": [ds_small]})

        # Also verify live CMIP6 search works
        sr6 = await client.search(
            Query(
                project="cmip6",
                experiment_id=["historical"],
                table_id=["Amon"],
                variable_id=["tas"],
                one_member=True,
                limit=2,
            )
        )
        assert sr6.total_matched >= 1 and sr6.datasets

        def checked_plan(output, layout):
            plan = build_plan(q7, sr_one, output, layout=layout, max_total_gb=0.1)
            info = plan.model_dump(mode="json", exclude={"files"})
            print(info)
            assert plan.disk_ok and not plan.exceeds_limit and not plan.warnings, info
            assert plan.files_to_download == 1 and plan.bytes_to_download > 0, info
            assert plan.files[0].sha256, info
            return plan

        # 1. Standard download + SHA-256 verification
        out_std = tmp_path / "live_std"
        plan_std = checked_plan(out_std, "compact")
        rep_std = await client.download(plan_std, DownloadConfig(concurrency=2))
        assert rep_std.downloaded == 1 and rep_std.failed == 0
        vr_std = client.verify(out_std)
        assert vr_std.ok == 1 and vr_std.failed == 0

        # 2. Segmented multi-range parallel download + SHA-256 verification
        out_seg = tmp_path / "live_seg"
        plan_seg = checked_plan(out_seg, "flat")
        rep_seg = await client.download(
            plan_seg,
            DownloadConfig(segmented=True, segment_min_bytes=1_000_000, segment_count=4),
        )
        assert rep_seg.downloaded == 1 and rep_seg.failed == 0
        vr_seg = client.verify(out_seg)
        assert vr_seg.ok == 1 and vr_seg.failed == 0
