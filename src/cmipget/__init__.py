"""Public API. Import heavy adapters only when requested."""
from __future__ import annotations

from importlib import import_module

_MODULES: dict[str, tuple[str, ...]] = {
    "cmipget._version": ("__version__",),
    "cmipget.client": ("CMIPClient",),
    "cmipget.discovery.requirements": ("read_requirements",),
    "cmipget.jobs.recovery": ("diagnose", "repair_plan"),
    "cmipget.models": (
        "AmbiguityWarning", "AssetSource", "AuditFileResult", "AuditReport", "CloudProvider",
        "CloudSearchResult", "CloudStoreRecord", "DatasetRecord", "DownloadConfig", "DownloadPlan",
        "DownloadReport", "ExportFormat", "FacetBucket", "FacetResult", "FileAsset",
        "FileDownloadResult", "JobRecord", "Layout", "PlannedFile", "Project", "Query",
        "ResolvedTerm", "SearchResult", "SemanticHint", "SingleCloudProvider", "SingleProject",
        "ValidationOutcome", "VerifyFileResult", "VerifyReport",
    ),
    "cmipget.output.citation": (
        "build_citations", "export_lockfile", "render_citations", "reproduce_from_lockfile",
    ),
    "cmipget.output.exporter": ("export_plan",),
    "cmipget.output.postprocess": (
        "FileValidator", "PostProcessor", "SubsetUnavailableError",
        "ValidationResult", "make_command_validator", "validate_netcdf_file",
    ),
    "cmipget.planning.planner": ("build_plan",),
    "cmipget.transfer.cloud": ("CloudUnavailableError",),
    "cmipget.transfer.errors": ("InsufficientDiskSpaceError",),
    "cmipget.transfer.mirrors": ("MirrorRule", "load_local_roots", "load_mirror_rules"),
    "cmipget.transfer.scheduler": ("download_plan",),
    "cmipget.validation.reconcile": ("reconcile",),
    "cmipget.validation.science": ("scientific_audit",),
    "cmipget.validation.verify": ("adopt_directory", "verify_manifest"),
}
_MAP = {name: mod for mod, names in _MODULES.items() for name in names}
__all__ = sorted(_MAP)
def __getattr__(name: str):
    if name not in _MAP:
        raise AttributeError(name)
    value = getattr(import_module(_MAP[name]), name)
    globals()[name] = value
    return value
def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
