from __future__ import annotations

import pytest

from cmipget.models import DatasetRecord, Query, parse_year_range
from cmipget.semantics import (
    analyze_ambiguities,
    collect_semantic_hints,
    file_overlaps_years,
    parse_filename_years,
    resolve_natural_terms,
    select_one_member,
)


def test_parse_year_range() -> None:
    assert parse_year_range(None) is None
    assert parse_year_range("2020") == (2020, 2020)
    assert parse_year_range("2015-2100") == (2015, 2100)
    with pytest.raises(ValueError):
        parse_year_range("2100-2015")
    with pytest.raises(ValueError):
        parse_year_range("not-a-year")


def test_parse_filename_years_and_overlap() -> None:
    assert (
        parse_filename_years(
            "tas_tavg-h2m-hxy-u_mon_glb_g121_CanESM6-0-MR_historical_r2i1p1f1_190001-190912.nc"
        )
        == (1900, 1909)
    )
    assert (
        parse_filename_years(
            "huss_tpt-h2m-hxy-u_3hr_glb_g110_UKESM1-3-LL_esm-scen7-h-AQ_r1i1p1f1_202201010300-205001010000.nc"
        )
        == (2022, 2050)
    )
    assert (
        parse_filename_years(
            "tas_subhr_glb_g110_Model_hist_r1i1p1f1_20220101030000-20220102000000.nc"
        )
        == (2022, 2022)
    )
    assert parse_filename_years("orog_fx_CanESM5_historical_r1i1p1f1_gn.nc") is None

    assert file_overlaps_years((1900, 1909), (1905, 1920)) is True
    assert file_overlaps_years((1900, 1909), (1910, 1920)) is False
    assert file_overlaps_years(None, (1910, 1920)) is True


def test_collect_semantic_hints_cross_gen_and_typos() -> None:
    q = Query(
        project="cmip7",
        source_id=["ACCESS-ESM1-5"],
        experiment_id=["ssp245"],
        table_id=["amon"],
    )
    summaries = {
        "source_id": ["ACCESS-ESM1-6", "CanESM6-0-MR"],
        "experiment_id": ["historical", "scen7-m", "esm-scen7-m"],
    }
    hints = collect_semantic_hints(q, "cmip7", summaries)
    exp_hints = [h for h in hints if h.field == "experiment_id" and h.value == "ssp245"]
    assert len(exp_hints) == 1
    assert "scen7-m" in exp_hints[0].suggested_values

    tbl_hints = {h.suggested_field: h.suggested_values for h in hints if h.field == "table_id"}
    assert tbl_hints["frequency"] == ["mon"]
    assert tbl_hints["realm"] == ["atmos"]

    src_hints = [h for h in hints if h.field == "source_id" and h.value == "ACCESS-ESM1-5"]
    assert "ACCESS-ESM1-6" in src_hints[0].suggested_values

    q6 = Query(project="cmip6", experiment_id=["scen7-h"], branding_suffix=["tavg-h2m-hxy-u"])
    hints6 = collect_semantic_hints(q6, "cmip6", {"experiment_id": ["ssp585"]})
    assert any("ssp585" in h.suggested_values for h in hints6)
    assert any(h.field == "branding_suffix" for h in hints6)


def test_resolve_natural_terms() -> None:
    res = resolve_natural_terms(
        ["地表气温", "最高气温", "日最高气温", "最低气温", "高排放", "月均"],
        project="cmip7",
    )
    by_in = {r.input_term: r for r in res}
    assert by_in["地表气温"].matches == ["tas"]
    assert by_in["最高气温"].matches == ["tasmax"]
    assert by_in["日最高气温"].matches == ["tasmax"]
    assert by_in["最低气温"].matches == ["tasmin"]
    assert "scen7-h" in by_in["高排放"].matches
    assert by_in["月均"].matches == ["mon"]

    res6 = resolve_natural_terms(["高排放", "precipitation"], project="cmip6")
    by_in6 = {r.input_term: r for r in res6}
    assert by_in6["高排放"].matches == ["ssp585"]
    assert by_in6["precipitation"].matches == ["pr"]


def test_select_one_member_and_ambiguity_warnings() -> None:
    def mk(var_lbl: str, suffix: str = "tavg-h2m-hxy-u") -> DatasetRecord:
        return DatasetRecord(
            id=f"ds-{var_lbl}-{suffix}",
            project="cmip7",
            source_id="CanESM6-0-MR",
            experiment_id="historical",
            variable_id="tas",
            branding_suffix=suffix,
            frequency="mon",
            variant_label=var_lbl,
            grid_label="g121",
            region="glb",
        )

    datasets = [
        mk("r10i1p1f1"),
        mk("r2i1p1f1"),
        mk("r1i1p1f1"),
        mk("r1i1p1f1", "tmaxavg-h2m-hxy-u"),
    ]
    q = Query(project="cmip7", variable_id=["tas"])
    warnings = analyze_ambiguities(q, datasets)
    w_fields = {w.field for w in warnings}
    assert {"variant_label", "branding_suffix"} <= w_fields

    # When one_member=True, variant_label ambiguity must not be emitted across distinct models.
    q_one = Query(project="cmip7", variable_id=["tas"], one_member=True)
    w_one = analyze_ambiguities(q_one, [mk("r1i1p1f1"), mk("r2i1p1f1")])
    assert all(w.field != "variant_label" for w in w_one)

    picked = select_one_member(datasets)
    assert len(picked) == 2
    assert all(d.variant_label == "r1i1p1f1" for d in picked)

    picked_no_r1 = select_one_member([mk("r10i1p1f1"), mk("r2i1p1f1")])
    assert len(picked_no_r1) == 1
    assert picked_no_r1[0].variant_label == "r2i1p1f1"
