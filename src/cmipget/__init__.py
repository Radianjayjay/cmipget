"""Public API. Import heavy adapters only when requested."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from cmipget.client import CMIPClient
    from cmipget.discovery.requirements import read_requirements
    from cmipget.jobs.recovery import diagnose, repair_plan
    from cmipget.models import (
        AmbiguityWarning,
        AssetSource,
        AuditFileResult,
        AuditReport,
        CloudProvider,
        CloudSearchResult,
        CloudStoreRecord,
        DatasetRecord,
        DownloadConfig,
        DownloadPlan,
        DownloadReport,
        ExportFormat,
        FacetBucket,
        FacetResult,
        FileAsset,
        FileDownloadResult,
        JobRecord,
        Layout,
        PlannedFile,
        Project,
        Query,
        ResolvedTerm,
        SearchResult,
        SemanticHint,
        SingleCloudProvider,
        SingleProject,
        ValidationOutcome,
        VerifyFileResult,
        VerifyReport,
        __version__,
    )
    from cmipget.output.exporter import export_plan
    from cmipget.output.postprocess import (
        FileValidator,
        PostProcessor,
        SubsetUnavailableError,
        ValidationResult,
        make_command_validator,
        validate_netcdf_file,
    )
    from cmipget.planning.planner import build_plan
    from cmipget.transfer.cloud import CloudUnavailableError
    from cmipget.transfer.errors import InsufficientDiskSpaceError
    from cmipget.transfer.mirrors import MirrorRule, load_local_roots, load_mirror_rules
    from cmipget.transfer.scheduler import download_plan
    from cmipget.validation.reconcile import reconcile
    from cmipget.validation.science import scientific_audit
    from cmipget.validation.verify import adopt_directory, verify_manifest

__all__ = [
    "diagnose",
    "reconcile",
    "read_requirements",
    "repair_plan",
    "scientific_audit",
    "__version__",
    "AmbiguityWarning",
    "AssetSource",
    "AuditFileResult",
    "AuditReport",
    "CMIPClient",
    "CloudProvider",
    "CloudSearchResult",
    "CloudStoreRecord",
    "CloudUnavailableError",
    "DatasetRecord",
    "DownloadConfig",
    "DownloadPlan",
    "DownloadReport",
    "ExportFormat",
    "FacetBucket",
    "FacetResult",
    "FileAsset",
    "FileDownloadResult",
    "FileValidator",
    "InsufficientDiskSpaceError",
    "JobRecord",
    "Layout",
    "MirrorRule",
    "PlannedFile",
    "PostProcessor",
    "Project",
    "Query",
    "ResolvedTerm",
    "SearchResult",
    "SemanticHint",
    "SingleCloudProvider",
    "SingleProject",
    "SubsetUnavailableError",
    "ValidationOutcome",
    "ValidationResult",
    "VerifyFileResult",
    "VerifyReport",
    "adopt_directory",
    "build_plan",
    "download_plan",
    "export_plan",
    "load_local_roots",
    "load_mirror_rules",
    "make_command_validator",
    "validate_netcdf_file",
    "verify_manifest",
]

_MODULES = {
    "CMIPClient": "cmipget.client",
    "read_requirements": "cmipget.discovery.requirements",
    "diagnose": "cmipget.jobs.recovery",
    "repair_plan": "cmipget.jobs.recovery",
    "export_plan": "cmipget.output.exporter",
    "FileValidator": "cmipget.output.postprocess",
    "PostProcessor": "cmipget.output.postprocess",
    "SubsetUnavailableError": "cmipget.output.postprocess",
    "ValidationResult": "cmipget.output.postprocess",
    "make_command_validator": "cmipget.output.postprocess",
    "validate_netcdf_file": "cmipget.output.postprocess",
    "build_plan": "cmipget.planning.planner",
    "CloudUnavailableError": "cmipget.transfer.cloud",
    "InsufficientDiskSpaceError": "cmipget.transfer.errors",
    "MirrorRule": "cmipget.transfer.mirrors",
    "load_local_roots": "cmipget.transfer.mirrors",
    "load_mirror_rules": "cmipget.transfer.mirrors",
    "download_plan": "cmipget.transfer.scheduler",
    "reconcile": "cmipget.validation.reconcile",
    "scientific_audit": "cmipget.validation.science",
    "adopt_directory": "cmipget.validation.verify",
    "verify_manifest": "cmipget.validation.verify",
}


def __getattr__(name: str):
    if name not in __all__:
        raise AttributeError(name)
    module = import_module(_MODULES.get(name, "cmipget.models"))
    value = getattr(module, name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(__all__))
