from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field, PrivateAttr, computed_field, field_validator

__version__ = "0.1.4"
USER_AGENT = f"cmipget/{__version__}"

Project = Literal["cmip7", "cmip6", "all"]
SingleProject = Literal["cmip7", "cmip6"]
NodeName = Literal["auto", "west", "east"]
Layout = Literal["compact", "drs", "flat"]
ExportFormat = Literal["urls", "aria2c", "wget", "globus", "opendap", "kerchunk", "csv", "idm"]
AssetSource = Literal["stac", "solr", "catalog_probe", "guessed", "local_pool"]
ValidationOutcome = Literal["ok", "corrupt", "unavailable"]
CloudProvider = Literal["all", "gcs", "aws"]
SingleCloudProvider = Literal["gcs", "aws"]

_YEAR_RANGE_RE = re.compile(r"^\s*(\d{4})(?:\s*[-–:]\s*(\d{4}))?\s*$")


def parse_year_range(years: str | None) -> tuple[int, int] | None:
    """Parse 'YYYY' or 'YYYY-YYYY' into an inclusive (start, end) tuple."""
    if years is None or not years.strip():
        return None
    m = _YEAR_RANGE_RE.match(years)
    if not m:
        raise ValueError(f"Invalid years '{years}'. Expected 'YYYY' or 'YYYY-YYYY'.")
    start = int(m.group(1))
    end = int(m.group(2)) if m.group(2) else start
    if start > end:
        raise ValueError(f"Invalid year range '{years}': start year {start} > end year {end}.")
    return start, end


class Query(BaseModel):
    project: Project = "cmip7"
    requirements: list[dict[str, str]] = Field(default_factory=list)
    source_id: list[str] = Field(default_factory=list)
    experiment_id: list[str] = Field(default_factory=list)
    variable_id: list[str] = Field(default_factory=list)
    frequency: list[str] = Field(default_factory=list)
    realm: list[str] = Field(default_factory=list)
    variant_label: list[str] = Field(default_factory=list)
    grid_label: list[str] = Field(default_factory=list)
    activity_id: list[str] = Field(default_factory=list)
    institution_id: list[str] = Field(default_factory=list)
    branding_suffix: list[str] = Field(default_factory=list)
    region: list[str] = Field(default_factory=list)
    table_id: list[str] = Field(default_factory=list)
    years: str | None = None
    one_member: bool = False
    latest: bool = True
    retracted: bool = False
    probe_missing: bool = False
    require_complete: bool = False
    with_cell_measures: bool = False
    solr_search: bool = False
    limit: int = Field(default=50, ge=1, le=5000)

    @field_validator("project", mode="before")
    @classmethod
    def _norm_project(cls, v: object) -> str:
        return str(v).strip().lower()

    @field_validator(
        "source_id",
        "experiment_id",
        "variable_id",
        "frequency",
        "realm",
        "variant_label",
        "grid_label",
        "activity_id",
        "institution_id",
        "branding_suffix",
        "region",
        "table_id",
        mode="before",
    )
    @classmethod
    def _split_list(cls, v: object) -> list[str]:
        if v is None:
            return []
        if isinstance(v, str):
            return [s.strip() for s in v.split(",") if s.strip()]
        if isinstance(v, (list, tuple, set)):
            out: list[str] = []
            for item in v:
                if item is None:
                    continue
                out.extend(s.strip() for s in str(item).split(",") if s.strip())
            return out
        return [str(v).strip()]

    @field_validator("years")
    @classmethod
    def _check_years(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            return None
        parse_year_range(cleaned)
        return cleaned


class SemanticHint(BaseModel):
    field: str
    value: str
    message: str
    suggested_field: str | None = None
    suggested_values: list[str] = Field(default_factory=list)


class ResolvedTerm(BaseModel):
    input_term: str
    field: str
    matches: list[str] = Field(default_factory=list)
    source: str


class FacetBucket(BaseModel):
    value: str
    count: int | None = None


class FacetResult(BaseModel):
    project: SingleProject
    node: str
    facets: dict[str, list[FacetBucket]]
    source: str
    warnings: list[str] = Field(default_factory=list)


class FileAsset(BaseModel):
    filename: str
    href: str
    alternate_urls: list[str] = Field(default_factory=list)
    size_bytes: int | None = None
    sha256: str | None = None
    local_path: str | None = None
    tracking_id: str | None = None
    node: str | None = None
    start_year: int | None = None
    end_year: int | None = None
    source: AssetSource = "stac"


class DatasetRecord(BaseModel):
    id: str
    project: SingleProject
    source_id: str | None = None
    experiment_id: str | None = None
    variable_id: str | None = None
    branding_suffix: str | None = None
    branded_name: str | None = None
    table_id: str | None = None
    frequency: str | None = None
    realm: list[str] = Field(default_factory=list)
    region: str | None = None
    variant_label: str | None = None
    grid_label: str | None = None
    activity_id: list[str] = Field(default_factory=list)
    institution_id: str | None = None
    version: str | None = None
    start_datetime: str | None = None
    end_datetime: str | None = None
    total_size_bytes: int | None = None
    files: list[FileAsset] = Field(default_factory=list)
    globus_url: str | None = None
    kerchunk_url: str | None = None
    pid: str | None = None
    discovery_node: str | None = None


class AmbiguityWarning(BaseModel):
    field: str
    distinct_count: int
    top_values: list[str]
    suggestion: str


class SearchResult(BaseModel):
    query: Query
    total_matched: int
    returned: int
    datasets: list[DatasetRecord]
    warnings: list[AmbiguityWarning] = Field(default_factory=list)
    hints: list[SemanticHint] = Field(default_factory=list)
    notices: list[str] = Field(default_factory=list)
    discovery_nodes: list[str] = Field(default_factory=list)


class PlannedFile(BaseModel):
    dataset_id: str
    dataset_version: str | None = None
    member: str | None = None
    grid: str | None = None
    discovery_node: str | None = None
    project: SingleProject
    source_id: str | None = None
    experiment_id: str | None = None
    variable_id: str | None = None
    filename: str
    dest_path: str
    urls: list[str]
    size_bytes: int | None = None
    sha256: str | None = None
    tracking_id: str | None = None
    pid: str | None = None
    source: AssetSource = "stac"
    local_source_path: str | None = None
    processed_path: str | None = None
    pending_check: Literal["external", "netcdf"] | None = None
    _verified: tuple | None = PrivateAttr(default=None)
    status: Literal["download", "skip_verified", "skip_local"] = "download"

    @computed_field
    def replica_count(self) -> int:
        return len(set(self.urls))


class DownloadPlan(BaseModel):
    coverage: list[dict] = Field(default_factory=list)
    discovery_health: dict[str, dict[str, int]] = Field(default_factory=dict)
    download_health: dict[str, str] = Field(default_factory=dict)
    routes: dict[str, list[dict]] = Field(default_factory=dict)
    deferred_repair: bool = False

    query: Query
    output_dir: str
    layout: Layout
    total_files: int
    files_to_download: int
    files_skipped: int
    files_reused_local: int = 0
    total_bytes: int
    bytes_to_download: int
    free_disk_bytes: int
    disk_ok: bool
    exceeds_limit: bool
    max_total_gb: float | None = None
    warnings: list[AmbiguityWarning] = Field(default_factory=list)
    hints: list[SemanticHint] = Field(default_factory=list)
    notices: list[str] = Field(default_factory=list)
    files: list[PlannedFile] = Field(default_factory=list)
    globus_urls: list[str] = Field(default_factory=list)
    kerchunk_urls: list[str] = Field(default_factory=list)

    def check_coverage(self) -> None:
        if self.query.requirements and (
            len(self.coverage) != len(self.query.requirements)
            or any(c["status"] != "ok" for c in self.coverage)
        ):
            raise ValueError("Incomplete requirements. Review plan.coverage before continuing.")

    def confirmation_reason(self) -> str:
        if any(f.status == "download" and f.size_bytes is None for f in self.files):
            return "At least one file has no published size. The total is unknown."
        return (
            f"Planned size {self.bytes_to_download / 1024**3:.2f} GiB exceeds "
            f"the limit of {self.max_total_gb} GiB."
        )


class DownloadConfig(BaseModel):
    node: NodeName = "auto"
    concurrency: int = Field(default=4, ge=1, le=32)
    proxy: str | None = None
    connect_timeout: float = Field(default=20.0, gt=0)
    read_timeout: float = Field(default=60.0, gt=0)
    min_speed_bps: int = Field(default=20_000, ge=0)
    stall_seconds: float = Field(default=30.0, gt=0)
    max_retries: int = Field(default=3, ge=0, le=10)
    recovery_rounds: int = Field(default=0, ge=0, le=12)
    verify_checksum: bool = True
    segmented: bool = False
    rate_limit_kib: int = Field(default=0, ge=0, le=10**9)
    segment_min_bytes: int = Field(default=32 * 1024 * 1024, ge=1)
    segment_count: int = Field(default=4, ge=2, le=16)
    fallback_node_lookup: bool = True
    solr_fallback: bool = True
    persist_host_stats: bool = True
    keep_awake: bool = True
    validate_netcdf: bool = False
    validate_cmd: str | None = None

    @field_validator("validate_cmd", mode="before")
    @classmethod
    def _validate_cmd_str(cls, v: object) -> str | None:
        if v is None:
            return None
        s = str(v).strip()
        if not s:
            return None
        if any(ord(c) < 32 or ord(c) == 127 for c in s):
            raise ValueError(f"Invalid control characters in validate_cmd: {v!r}")
        return s

    @field_validator("proxy", mode="before")
    @classmethod
    def _validate_proxy(cls, v: object) -> str | None:
        if v is None:
            return None
        s = str(v).strip()
        if not s:
            return None
        if any(ord(c) < 32 or ord(c) == 127 or c.isspace() for c in s):
            raise ValueError(f"Invalid proxy URL: {v!r}")
        if not s.startswith(("http://", "https://", "socks5://", "socks5h://")):
            raise ValueError(
                f"Invalid proxy scheme in {s!r}; expected http://, https://, socks5://, or socks5h://"
            )
        return s


class FileDownloadResult(BaseModel):
    reused_bytes: int = 0
    wasted_bytes: int = 0
    error_type: str | None = None
    retry_after: float = 0
    filename: str
    dest_path: str
    planned_dest_path: str | None = None
    status: Literal["downloaded", "skipped", "failed"]
    bytes_downloaded: int = 0
    size_bytes: int | None = None
    sha256: str | None = None
    sha256_verified: bool = False
    source: AssetSource | Literal["local_reuse"] = "stac"
    url_used: str | None = None
    error: str | None = None
    readability: ValidationOutcome | None = None


class DownloadReport(BaseModel):
    output_dir: str
    layout: Layout
    started_at: str
    finished_at: str
    total_files: int
    downloaded: int
    skipped: int
    failed: int
    total_bytes_downloaded: int
    manifest_path: str
    results: list[FileDownloadResult]


class VerifyFileResult(BaseModel):
    filename: str
    dest_path: str
    status: Literal[
        "ok", "missing", "size_mismatch", "checksum_mismatch", "no_checksum", "size_ok", "corrupt"
    ]
    expected_sha256: str | None = None
    actual_sha256: str | None = None
    source: str | None = None
    readability: ValidationOutcome | None = None
    detail: str | None = None


class VerifyReport(BaseModel):
    no_checksum: int = 0
    size_ok: int = 0
    checks_pending: int = 0
    manifest_path: str
    total: int
    ok: int
    failed: int
    results: list[VerifyFileResult]


class JobRecord(BaseModel):
    job_id: str
    dataset_label: str = ""
    size_known: bool = True
    status: Literal[
        "queued",
        "paused",
        "running",
        "completed",
        "completed_with_errors",
        "failed",
        "cancelled",
    ]
    created_at: str
    updated_at: str
    pid: int | None = None
    output_dir: str
    total_files: int
    completed_files: int = 0
    skipped_files: int = 0
    failed_files: int = 0
    bytes_downloaded: int = 0
    total_bytes: int = 0
    current_file: str | None = None
    error: str | None = None
    plan_path: str
    report_path: str | None = None
    runtime: dict[str, str] = Field(default_factory=dict)
    authorization: dict = Field(default_factory=dict)
    handoff: dict[str, str] = Field(default_factory=dict)
    priority: Literal["low", "normal", "high"] = "normal"
    session_bytes: int = 0
    session_bps: float = 0
    restarts: int = 0
    waiting_for: str | None = None


class CloudStoreRecord(BaseModel):
    provider: SingleCloudProvider
    project: Literal["cmip6"] = "cmip6"
    activity_id: str | None = None
    institution_id: str | None = None
    source_id: str
    experiment_id: str
    member_id: str
    table_id: str
    variable_id: str
    grid_label: str
    version: str | None = None
    zstore: str
    https_url: str
    source_notice: str = (
        "Cloud Zarr mirror (Pangeo/AWS/GCS); not bit-identical to original ESGF NetCDF "
        "and has no ESGF SHA-256."
    )


class CloudSearchResult(BaseModel):
    query: Query
    providers: list[SingleCloudProvider]
    total_matched: int
    returned: int
    stores: list[CloudStoreRecord] = Field(default_factory=list)
    notices: list[str] = Field(default_factory=list)


class AuditFileResult(BaseModel):
    filename: str
    dest_path: str
    dataset_id: str | None = None
    source: str | None = None
    status: Literal[
        "current",
        "retracted",
        "superseded",
        "not_found",
        "unindexed",
        "cloud_mirror",
        "error",
    ]
    latest_dataset_id: str | None = None
    latest_version: str | None = None
    message: str | None = None


class AuditReport(BaseModel):
    manifest_path: str
    total: int
    current: int
    retracted: int
    superseded: int
    unindexed: int
    cloud_mirror: int = 0
    errors: int
    results: list[AuditFileResult]
