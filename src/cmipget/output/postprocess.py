from __future__ import annotations

import importlib
import shlex
import subprocess
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from cmipget.models import PlannedFile, ValidationOutcome

NETCDF_LOCK = threading.Lock()


class SubsetUnavailableError(RuntimeError):
    """Raised when optional subsetting dependencies (cmipget[subset]) are missing."""


class PostProcessor(Protocol):
    """Hook executed after a downloaded file passes verification (reserved for v0.2 subset)."""

    async def process(self, file_path: Path, item: PlannedFile) -> Path: ...


@dataclass(frozen=True)
class ValidationResult:
    """Result of optional scientific data readability check."""

    status: ValidationOutcome
    detail: str | None = None


FileValidator = Callable[[Path, str | None], ValidationResult | Awaitable[ValidationResult]]


def _check_nc_vars(vars_map: Any, variable_id: str | None, fallback: Any = None) -> None:
    if not vars_map and not fallback:
        raise ValueError("NetCDF file contains no variables.")
    if variable_id is not None:
        pool = vars_map if variable_id in vars_map else (fallback or {})
        if variable_id not in pool:
            raise ValueError(f"Expected variable {variable_id!r} missing from NetCDF file.")
        field = pool[variable_id]
        for i in (0, -1):
            field[(i,) * len(field.shape)]


def validate_netcdf_file(file_path: Path, variable_id: str | None = None) -> ValidationResult:
    """Validate NetCDF/HDF5 readability with optional netCDF4, h5netcdf, or xarray."""
    with NETCDF_LOCK:
        return _read_netcdf(file_path, variable_id)


def _read_netcdf(file_path, variable_id):
    for name in ("netCDF4", "h5netcdf", "xarray"):
        try:
            mod = importlib.import_module(name)
        except (ImportError, OSError):
            continue
        ds: Any = None
        try:
            if name == "netCDF4":
                ds = mod.Dataset(str(file_path), mode="r")
                _check_nc_vars(getattr(ds, "variables", {}), variable_id)
                return ValidationResult("ok")
            if name == "h5netcdf":
                with mod.File(str(file_path), mode="r") as h5f:
                    _check_nc_vars(getattr(h5f, "variables", {}), variable_id)
                return ValidationResult("ok")
            ds = mod.open_dataset(file_path, decode_times=False, decode_cf=False)
            _check_nc_vars(
                getattr(ds, "data_vars", {}), variable_id, fallback=getattr(ds, "variables", {})
            )
            return ValidationResult("ok")
        except (ImportError, ModuleNotFoundError) as exc:
            return ValidationResult("unavailable", f"{name}: {exc}")
        except ValueError as exc:
            msg = str(exc).lower()
            if name == "xarray" and (
                "currently installed io backends" in msg or "unrecognized engine" in msg
            ):
                return ValidationResult("unavailable", str(exc))
            return ValidationResult("corrupt", f"{name}: {exc}")
        except OSError as exc:
            if name == "h5netcdf" and "signature" in str(exc).lower():
                continue
            if isinstance(exc, PermissionError):
                return ValidationResult("unavailable", str(exc))
            return ValidationResult("corrupt", f"{name}: {exc}")
        except Exception as exc:
            return ValidationResult("unavailable", f"{name}: {exc}")
        finally:
            if ds is not None and name != "h5netcdf":
                try:
                    ds.close()
                except Exception:
                    pass
    return ValidationResult(
        "unavailable", "No optional NetCDF reader installed (netCDF4, h5netcdf, xarray)."
    )


def make_command_validator(command: str, *, timeout: float = 30.0) -> FileValidator:
    """Build a shell=False external readability validator callable."""
    cleaned = command.strip()
    if not cleaned or any(ord(c) < 32 or ord(c) == 127 for c in cleaned):
        raise ValueError(f"Invalid validation command: {command!r}")
    tokens = shlex.split(cleaned)
    if not tokens:
        raise ValueError("Validation command cannot be empty.")

    def _run(file_path: Path, variable_id: str | None = None) -> ValidationResult:
        var = variable_id or ""
        argv = [t.replace("{path}", str(file_path)).replace("{variable}", var) for t in tokens]
        if not any("{path}" in t for t in tokens):
            argv.append(str(file_path))
        try:
            proc = subprocess.run(
                argv, shell=False, capture_output=True, text=True, timeout=timeout, check=False
            )
        except (FileNotFoundError, PermissionError) as exc:
            return ValidationResult("unavailable", str(exc))
        except subprocess.TimeoutExpired as exc:
            return ValidationResult("unavailable", f"Timed out after {timeout:.1f}s: {exc}")
        if proc.returncode == 0:
            return ValidationResult("ok")
        out = f"{proc.stderr or ''}\n{proc.stdout or ''}".strip()
        low = out.lower()
        if (
            proc.returncode < 0
            or proc.returncode in (125, 126, 127)
            or any(m in low for m in ("modulenotfounderror", "importerror", "command not found"))
        ):
            return ValidationResult("unavailable", out or f"exit {proc.returncode}")
        return ValidationResult("corrupt", out or f"exit {proc.returncode}")

    return _run


def resolve_validator(
    *,
    validator: FileValidator | None = None,
    validate_netcdf: bool = False,
    validate_cmd: str | None = None,
) -> FileValidator | None:
    if validator is not None:
        return validator
    if validate_cmd:
        return make_command_validator(validate_cmd)
    return validate_netcdf_file if validate_netcdf else None
