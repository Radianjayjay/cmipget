"""Bug-derived Hypothesis properties for URL security, SSRF, paths, symlinks, cloud, and export."""

from __future__ import annotations

import asyncio
import ipaddress
import tempfile
from pathlib import Path

import pytest
from hypothesis import assume, given
from hypothesis import strategies as st

from cmipget.core.paths import _assert_no_symlink_components, is_safe_nc_name, safe_rel_path
from cmipget.core.security import is_safe_http_url, same_origin, sanitize_download_urls
from cmipget.discovery.cloud import validate_zstore
from cmipget.models import (
    DatasetRecord,
    DownloadConfig,
    DownloadPlan,
    FileAsset,
    PlannedFile,
    Query,
)
from cmipget.output.exporter import export_plan
from cmipget.planning.layout import resolve_dest_path
from cmipget.transfer.engine import _reuse_local
from cmipget.transfer.mirrors import MirrorRule, expand_mirror_urls
from tests.property import FS_SETTINGS, PURE_SETTINGS

# ---------------------------------------------------------------------------
# Reusable Hypothesis strategies
# ---------------------------------------------------------------------------

_ALNUM = "abcdefghijklmnopqrstuvwxyz0123456789"
_SAFE_LABEL = st.text(alphabet=_ALNUM + "-", min_size=1, max_size=12).filter(
    lambda s: s[0].isalnum() and s[-1].isalnum() and "--" not in s
)
_PUBLIC_HOST = st.builds(
    lambda a, b: f"{a}.{b}.org",
    _SAFE_LABEL,
    _SAFE_LABEL,
)
_SAFE_PATH_SEG = st.text(alphabet=_ALNUM + "_-", min_size=1, max_size=14)
_SAFE_NC_NAME = st.builds(lambda stem: f"{stem}.nc", _SAFE_PATH_SEG)
_CTRL_CHAR = st.sampled_from([chr(c) for c in list(range(0, 32)) + [127]])
_BAD_URL_CHAR = st.one_of(_CTRL_CHAR, st.sampled_from([" ", "\t", "\r", "\n", "\\"]))
_HEX64 = st.text(alphabet="0123456789abcdef", min_size=64, max_size=64)

_PRIVATE_IPV4 = st.one_of(
    st.builds(
        lambda b, c, d: f"127.{b}.{c}.{d}",
        st.integers(0, 255), st.integers(0, 255), st.integers(0, 255),
    ),
    st.builds(
        lambda b, c, d: f"10.{b}.{c}.{d}",
        st.integers(0, 255), st.integers(0, 255), st.integers(0, 255),
    ),
    st.builds(
        lambda b, c, d: f"172.{b}.{c}.{d}",
        st.integers(16, 31), st.integers(0, 255), st.integers(0, 255),
    ),
    st.builds(
        lambda c, d: f"192.168.{c}.{d}",
        st.integers(0, 255), st.integers(0, 255),
    ),
    st.builds(
        lambda c, d: f"169.254.{c}.{d}",
        st.integers(0, 255), st.integers(0, 255),
    ),
    st.builds(
        lambda b, c, d: f"100.{b}.{c}.{d}",
        st.integers(64, 127), st.integers(0, 255), st.integers(0, 255),
    ),
    st.builds(
        lambda b, c, d: f"0.{b}.{c}.{d}",
        st.integers(0, 255), st.integers(0, 255), st.integers(0, 255),
    ),
)

_NON_GLOBAL_IPV6 = st.one_of(
    st.just("::1"),
    st.just("::"),
    st.builds(lambda x: f"fe80::{x:x}", st.integers(1, 0xFFFF)),
    st.builds(lambda x: f"fc00::{x:x}", st.integers(1, 0xFFFF)),
    st.builds(lambda x: f"fd12:3456::{x:x}", st.integers(1, 0xFFFF)),
    st.builds(lambda d: f"::ffff:127.0.0.{d}", st.integers(1, 254)),
    st.builds(lambda d: f"::ffff:10.0.0.{d}", st.integers(1, 254)),
)


# ---------------------------------------------------------------------------
# BUG-01 .. BUG-10: URL sanitization, SSRF, HTTP->HTTPS upgrade, same_origin
# ---------------------------------------------------------------------------


@PURE_SETTINGS
@given(
    host=_PUBLIC_HOST,
    dup=st.sampled_from(["CMIP6/CMIP6", "cmip6/cmip6", "CMIP7/CMIP7", "cmip7/cmip7"]),
    prefix=st.lists(_SAFE_PATH_SEG, max_size=2),
    fname=_SAFE_NC_NAME,
)
def test_bug01_sanitize_drops_duplicate_project_segments(
    host: str, dup: str, prefix: list[str], fname: str
) -> None:
    """BUG-01: sanitize_download_urls must drop dirty duplicate /CMIP6/CMIP6/ and /CMIP7/CMIP7/."""
    head = "/" + "/".join(prefix) if prefix else ""
    url = f"https://{host}{head}/{dup}/{fname}"
    clean, dropped = sanitize_download_urls([url], filename=fname)
    assert clean == []
    assert dropped == ["duplicate_project_path"]


@PURE_SETTINGS
@given(
    host=_PUBLIC_HOST,
    segs=st.lists(_SAFE_PATH_SEG, min_size=1, max_size=3),
    suffix=st.sampled_from(["/", "/catalog.xml", "/catalog.html", "/CATALOG.XML", "/Catalog.Html"]),
    fname=_SAFE_NC_NAME,
)
def test_bug02_sanitize_drops_directory_urls_for_netcdf(
    host: str, segs: list[str], suffix: str, fname: str
) -> None:
    """BUG-02: sanitize_download_urls must reject directory/THREDDS catalog URLs for .nc files."""
    url = f"https://{host}/{'/'.join(segs)}{suffix}"
    clean, dropped = sanitize_download_urls([url], filename=fname)
    assert clean == []
    assert dropped == ["directory_url"]


@PURE_SETTINGS
@given(
    host=_PUBLIC_HOST,
    seg=_SAFE_PATH_SEG,
    bad=_BAD_URL_CHAR,
    pos=st.sampled_from(["host", "path", "end"]),
    allow_private=st.booleans(),
)
def test_bug03_rejects_control_whitespace_and_backslash_in_urls(
    host: str, seg: str, bad: str, pos: str, allow_private: bool
) -> None:
    """BUG-03: Control chars, whitespace, and backslashes in URLs are always rejected."""
    if pos == "host":
        url = f"https://{host}{bad}/data/{seg}.nc"
    elif pos == "path":
        url = f"https://{host}/data/{seg}{bad}tail.nc"
    else:
        url = f"https://{host}/data/{seg}.nc{bad}"
    assert not is_safe_http_url(url, allow_private=allow_private)
    clean, dropped = sanitize_download_urls(
        [url], filename=f"{seg}.nc", allow_private=allow_private
    )
    assert clean == []
    assert dropped == ["unsafe_url"]


@PURE_SETTINGS
@given(
    user=_SAFE_PATH_SEG,
    passwd=st.one_of(st.none(), _SAFE_PATH_SEG),
    host=_PUBLIC_HOST,
    fname=_SAFE_NC_NAME,
)
def test_bug04_rejects_embedded_credentials_in_untrusted_urls(
    user: str, passwd: str | None, host: str, fname: str
) -> None:
    """BUG-04: Untrusted discovery/download URLs embedding user[:pass]@ must be rejected."""
    auth = f"{user}:{passwd}" if passwd is not None else user
    url = f"https://{auth}@{host}/data/{fname}"
    assert not is_safe_http_url(url, allow_private=False)
    clean, dropped = sanitize_download_urls([url], filename=fname, allow_private=False)
    assert clean == []
    assert dropped == ["unsafe_url"]


@PURE_SETTINGS
@given(ip=_PRIVATE_IPV4, fname=_SAFE_NC_NAME)
def test_bug05_ssrf_blocks_non_global_ipv4(ip: str, fname: str) -> None:
    """BUG-05: SSRF guard blocks loopback, RFC1918, CGNAT, link-local, and 0.0.0.0/8 IPv4."""
    assert not ipaddress.ip_address(ip).is_global
    url = f"https://{ip}/data/{fname}"
    assert not is_safe_http_url(url, allow_private=False)
    clean, dropped = sanitize_download_urls([url], filename=fname, allow_private=False)
    assert clean == []
    assert dropped == ["unsafe_url"]


@PURE_SETTINGS
@given(ip6=_NON_GLOBAL_IPV6, fname=_SAFE_NC_NAME)
def test_bug06_ssrf_blocks_non_global_ipv6(ip6: str, fname: str) -> None:
    """BUG-06: SSRF guard blocks loopback, link-local, ULA, and IPv4-mapped private IPv6."""
    assert not ipaddress.ip_address(ip6).is_global
    url = f"https://[{ip6}]/data/{fname}"
    assert not is_safe_http_url(url, allow_private=False)
    clean, dropped = sanitize_download_urls([url], filename=fname, allow_private=False)
    assert clean == []
    assert dropped == ["unsafe_url"]


@PURE_SETTINGS
@given(
    sub=st.one_of(st.none(), _SAFE_LABEL),
    case_fn=st.sampled_from([str.lower, str.upper, str.title]),
    trailing_dot=st.booleans(),
    fname=_SAFE_NC_NAME,
)
def test_bug07_ssrf_blocks_localhost_and_subdomains(
    sub: str | None, case_fn, trailing_dot: bool, fname: str
) -> None:
    """BUG-07: SSRF guard blocks localhost and *.localhost regardless of casing or trailing dot."""
    base = case_fn("localhost")
    host = f"{sub}.{base}" if sub else base
    if trailing_dot:
        host += "."
    url = f"http://{host}/data/{fname}"
    assert not is_safe_http_url(url, allow_private=False)


@PURE_SETTINGS
@given(
    host=_PUBLIC_HOST,
    fname=_SAFE_NC_NAME,
    port=st.one_of(st.none(), st.integers(min_value=81, max_value=65535)),
)
def test_bug08_http_upgrade_to_https_preserves_http_fallback(
    host: str, fname: str, port: int | None
) -> None:
    """BUG-08: Default-port public HTTP URLs upgrade to HTTPS first while keeping HTTP fallback."""
    netloc = f"{host}:{port}" if port is not None else host
    raw = f"http://{netloc}/thredds/fileServer/{fname}"
    clean, dropped = sanitize_download_urls([raw], filename=fname)
    assert dropped == []
    if port is None:
        assert clean == [f"https://{host}/thredds/fileServer/{fname}", raw]
    else:
        assert clean == [raw]


@PURE_SETTINGS
@given(
    host=_PUBLIC_HOST,
    empty_path=st.sampled_from(["", "/"]),
    fnames=st.lists(_SAFE_NC_NAME, min_size=1, max_size=5),
)
def test_bug09_sanitize_deduplicates_and_drops_empty_path(
    host: str, empty_path: str, fnames: list[str]
) -> None:
    """BUG-09: Empty/root paths are dropped as empty_path and valid URLs deduplicate in order."""
    valid = [f"https://{host}/data/{fn}" for fn in fnames]
    urls = [f"https://{host}{empty_path}", *valid, *valid]
    clean, dropped = sanitize_download_urls(urls, filename="sample.nc")
    assert dropped == ["empty_path"]
    assert clean == list(dict.fromkeys(valid))


@PURE_SETTINGS
@given(
    scheme=st.sampled_from(["http", "https"]),
    host=_PUBLIC_HOST,
    path_a=_SAFE_PATH_SEG,
    path_b=_SAFE_PATH_SEG,
    alt_port=st.integers(min_value=8000, max_value=9000),
)
def test_bug10_same_origin_default_ports_trailing_dots_and_credentials(
    scheme: str, host: str, path_a: str, path_b: str, alt_port: int
) -> None:
    """BUG-10: same_origin normalizes default ports (80/443), case, trailing dots; rejects creds."""
    default_port = 443 if scheme == "https" else 80
    u_bare = f"{scheme}://{host}/{path_a}"
    u_port = f"{scheme}://{host.upper()}.:{default_port}/{path_b}"
    u_diff_port = f"{scheme}://{host}:{alt_port}/{path_a}"
    u_diff_scheme = f"{'http' if scheme == 'https' else 'https'}://{host}/{path_a}"
    u_creds = f"{scheme}://user:pw@{host}/{path_a}"

    assert same_origin(u_bare, u_bare)
    assert same_origin(u_bare, u_port)
    assert same_origin(u_port, u_bare)
    assert not same_origin(u_bare, u_diff_port)
    assert not same_origin(u_bare, u_diff_scheme)
    assert not same_origin(u_bare, u_creds)


# ---------------------------------------------------------------------------
# BUG-11 .. BUG-18: Path safety, symlinks, layout, cloud zstore, export, mirrors
# ---------------------------------------------------------------------------


@PURE_SETTINGS
@given(
    bad_rel=st.one_of(
        st.builds(lambda s: f"/{s}", _SAFE_PATH_SEG),
        st.builds(lambda a, b: f"{a}/../{b}", _SAFE_PATH_SEG, _SAFE_PATH_SEG),
        st.builds(lambda a, b: f"{a}\\..\\{b}", _SAFE_PATH_SEG, _SAFE_PATH_SEG),
        st.builds(lambda a: f"../{a}", _SAFE_PATH_SEG),
        st.builds(lambda a: f"C:/{a}", _SAFE_PATH_SEG),
        st.builds(lambda a, c: f"{a}{c}file.nc", _SAFE_PATH_SEG, _CTRL_CHAR),
    )
)
def test_bug11_safe_rel_path_blocks_traversal_and_absolute_paths(bad_rel: str) -> None:
    """BUG-11: safe_rel_path blocks absolute, .., backslash traversal, and drive paths."""
    assert safe_rel_path(bad_rel) is None
    assert safe_rel_path(bad_rel, strict=True) is None


@PURE_SETTINGS
@given(
    stem=_SAFE_PATH_SEG,
    bad_ch=st.sampled_from(["/", "\\", "..", " ", "?", "#", "%", "\x00", "\n"]),
)
def test_bug12_is_safe_nc_name_rejects_separators_traversal_and_metachars(
    stem: str, bad_ch: str
) -> None:
    """BUG-12: is_safe_nc_name accepts clean .nc basenames and rejects traversal/metachars."""
    assert is_safe_nc_name(f"{stem}.nc")
    assert not is_safe_nc_name(f"{stem}{bad_ch}tail.nc")
    assert not is_safe_nc_name(f"{stem}.txt")


@FS_SETTINGS
@given(
    layout=st.sampled_from(["compact", "drs", "flat"]),
    fname=_SAFE_NC_NAME,
    bad_local=st.one_of(
        st.just("../../etc/passwd"),
        st.just("/etc/passwd"),
        st.just("CMIP6/../../escape.nc"),
        st.just("C:\\evil\\file.nc"),
    ),
)
def test_bug13_resolve_dest_path_containment_and_drs_escape_rejection(
    tmp_path: Path, layout: str, fname: str, bad_local: str
) -> None:
    """BUG-13: resolve_dest_path stays strictly inside output_dir and rejects DRS path escapes."""
    with tempfile.TemporaryDirectory(dir=tmp_path) as td:
        root = Path(td).resolve()
        ds = DatasetRecord(
            id="CMIP6.test", project="cmip6", source_id="ACCESS-CM2",
            experiment_id="historical", variable_id="tas",
        )
        good_asset = FileAsset(
            filename=fname, href=f"https://esgf.example.org/{fname}",
            local_path=f"CMIP6/CMIP/CSIRO/ACCESS-CM2/{fname}",
        )
        dest = resolve_dest_path(root, layout, ds, good_asset)
        assert dest.is_relative_to(root)

        if layout == "drs":
            bad_asset = FileAsset(
                filename=fname, href=f"https://esgf.example.org/{fname}", local_path=bad_local
            )
            with pytest.raises(ValueError, match="Unsafe DRS path"):
                resolve_dest_path(root, "drs", ds, bad_asset)


@FS_SETTINGS
@given(
    sub=_SAFE_PATH_SEG,
    fname=_SAFE_NC_NAME,
    escape_dir=st.booleans(),
)
def test_bug14_symlink_and_postprocess_path_escape_rejected(
    tmp_path: Path, sub: str, fname: str, escape_dir: bool
) -> None:
    """BUG-14: Symlink components in dest paths and escaping processed_path are always rejected."""
    with tempfile.TemporaryDirectory(dir=tmp_path) as td:
        base = Path(td).resolve()
        out_dir = base / "out"
        outside = base / "outside"
        out_dir.mkdir()
        outside.mkdir()

        if escape_dir:
            link = out_dir / sub
            link.symlink_to(outside, target_is_directory=True)
            target = link / fname
        else:
            (out_dir / sub).mkdir()
            target = out_dir / sub / fname
            target.symlink_to(outside / fname)

        with pytest.raises(ValueError, match="symlink|escapes"):
            _assert_no_symlink_components(target, out_dir)

        # Also verify _reuse_local refuses processed_path escaping output_dir
        escaped_file = outside / fname
        escaped_file.write_bytes(b"data")
        item = PlannedFile(
            dataset_id="ds1", project="cmip6", filename=fname,
            dest_path=str(out_dir / fname), urls=["https://esgf.example.org/" + fname],
            status="skip_verified", processed_path=str(escaped_file),
        )
        with pytest.raises(ValueError, match="escapes"):
            asyncio.run(_reuse_local(item, out_dir / fname, out_dir, DownloadConfig(), None, None))


@PURE_SETTINGS
@given(
    provider=st.sampled_from(["gcs", "aws"]),
    bucket=_SAFE_PATH_SEG,
    path_seg=_SAFE_PATH_SEG,
    attack=st.sampled_from([
        "chain", "traversal", "wrong_scheme", "backslash", "query", "fragment", "space", "empty",
    ]),
)
def test_bug15_validate_zstore_blocks_chaining_traversal_and_bad_schemes(
    provider: str, bucket: str, path_seg: str, attack: str
) -> None:
    """BUG-15: validate_zstore blocks :: protocol chaining, .. traversal, and wrong schemes."""
    good_scheme = "gs://" if provider == "gcs" else "s3://"
    wrong_scheme = "s3://" if provider == "gcs" else "gs://"

    good = f"{good_scheme}{bucket}/{path_seg}/store.zarr"
    assert validate_zstore(good, provider) == good

    payloads = {
        "chain": f"{good_scheme}{bucket}/{path_seg}::file:///etc/passwd",
        "traversal": f"{good_scheme}{bucket}/../{path_seg}",
        "wrong_scheme": f"{wrong_scheme}{bucket}/{path_seg}",
        "backslash": f"{good_scheme}{bucket}\\{path_seg}",
        "query": f"{good_scheme}{bucket}/{path_seg}?token=1",
        "fragment": f"{good_scheme}{bucket}/{path_seg}#frag",
        "space": f"{good_scheme}{bucket}/ {path_seg}",
        "empty": f"{good_scheme}///",
    }
    with pytest.raises(ValueError):
        validate_zstore(payloads[attack], provider)


@PURE_SETTINGS
@given(
    fmt=st.sampled_from(["urls", "aria2c", "wget", "csv"]),
    ctrl=st.sampled_from(["\n", "\r", "\x00"]),
    formula_prefix=st.sampled_from(["=", "+", "-", "@"]),
    host=_PUBLIC_HOST,
    fname=_SAFE_NC_NAME,
)
def test_bug16_export_plan_blocks_newline_and_csv_formula_injection(
    fmt: str, ctrl: str, formula_prefix: str, host: str, fname: str
) -> None:
    """BUG-16: export_plan rejects newline/control injection in URLs/paths and CSV formula cells."""
    bad_url_pf = PlannedFile(
        dataset_id="ds1", project="cmip6", filename=fname,
        dest_path=f"/tmp/out/{fname}", urls=[f"https://{host}/a{ctrl}b/{fname}"],
        size_bytes=10, status="download",
    )
    plan_bad_url = DownloadPlan(
        query=Query(project="cmip6"), output_dir="/tmp/out", layout="flat",
        total_files=1, files_to_download=1, files_skipped=0,
        total_bytes=10, bytes_to_download=10, free_disk_bytes=10**12,
        disk_ok=True, exceeds_limit=False, files=[bad_url_pf],
    )
    with pytest.raises(ValueError, match="Unsafe URL"):
        export_plan(plan_bad_url, fmt)

    # CSV spreadsheet formula injection in dest_path
    formula_pf = PlannedFile(
        dataset_id="ds1", project="cmip6", filename=fname,
        dest_path=f"{formula_prefix}CMD('calc')/{fname}",
        urls=[f"https://{host}/data/{fname}"], size_bytes=10, status="download",
    )
    plan_formula = plan_bad_url.model_copy(update={"files": [formula_pf]})
    with pytest.raises(ValueError, match="Unsafe spreadsheet path"):
        export_plan(plan_formula, "csv")


@PURE_SETTINGS
@given(
    host=_PUBLIC_HOST,
    evil_suffix=_SAFE_LABEL,
    fname=_SAFE_NC_NAME,
)
def test_bug17_mirror_prefix_rewrite_respects_path_boundary_and_priority(
    host: str, evil_suffix: str, fname: str
) -> None:
    """BUG-17: Mirror prefix rules ignore lookalike hosts and keep prefer/fallback order."""
    src_prefix = f"https://{host}"
    lookalike_url = f"https://{host}.{evil_suffix}.net/data/{fname}"
    real_url = f"https://{host}/data/{fname}"
    prefer_rule = MirrorRule(
        match_prefix=src_prefix, replace_prefix="https://fast.mirror.org", priority="prefer"
    )
    fallback_rule = MirrorRule(
        match_prefix=src_prefix, replace_prefix="https://slow.mirror.org", priority="fallback"
    )

    # Lookalike domain must NOT be rewritten
    expanded_evil = expand_mirror_urls([lookalike_url], None, [prefer_rule, fallback_rule])
    assert expanded_evil == [lookalike_url]

    # Genuine prefix matches in strict prefer -> original -> fallback order without duplicates
    expanded_real = expand_mirror_urls([real_url], None, [prefer_rule, fallback_rule])
    assert expanded_real == [
        f"https://fast.mirror.org/data/{fname}",
        real_url,
        f"https://slow.mirror.org/data/{fname}",
    ]


@PURE_SETTINGS
@given(
    bad_scheme=st.sampled_from(["ftp://", "file://", "javascript://", "gopher://", ""]),
    host=_PUBLIC_HOST,
    ctrl=_CTRL_CHAR,
)
def test_bug18_download_config_rejects_bad_proxy_and_control_validate_cmd(
    bad_scheme: str, host: str, ctrl: str
) -> None:
    """BUG-18: DownloadConfig rejects non-http/socks proxy schemes and control chars in commands."""
    assume(bad_scheme != "")
    with pytest.raises(ValueError):
        DownloadConfig(proxy=f"{bad_scheme}{host}:8080")
    with pytest.raises(ValueError):
        DownloadConfig(proxy=f"http://{host}/{ctrl}path")
    with pytest.raises(ValueError):
        DownloadConfig(validate_cmd=f"ncdump -h{ctrl}evil")
