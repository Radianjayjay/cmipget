from __future__ import annotations

import contextlib
import importlib
import shlex
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from subprocess import TimeoutExpired, run
from typing import Any, Protocol

from cmipget.core.security import has_control_chars
from cmipget.models import PlannedFile, ValidationOutcome

NETCDF_LOCK = threading.Lock()
_XR_NO_BACKEND = ("currently installed io backends", "unrecognized engine")
_CMD_UNAVAIL = ("modulenotfounderror", "importerror", "command not found")


class SubsetUnavailableError(RuntimeError):
    """Raised when optional subsetting dependencies (cmipget[subset]) are missing."""


class PostProcessor(Protocol):
    async def process(self, file_path: Path, item: PlannedFile) -> Path: ...


@dataclass(frozen=True)
class ValidationResult:
    status: ValidationOutcome
    detail: str | None = None


FileValidator = Callable[[Path, str | None], ValidationResult | Awaitable[ValidationResult]]
_VR = ValidationResult


def _check_nc_vars(vars_map: Any, var: str | None, fallback: Any = None) -> None:
    if not vars_map and not fallback:
        raise ValueError("NetCDF file contains no variables.")
    if var is not None:
        pool = vars_map if var in vars_map else (fallback or {})
        if var not in pool:
            raise ValueError(f"Expected variable {var!r} missing from NetCDF file.")
        f = pool[var]
        f[(0,) * len(f.shape)], f[(-1,) * len(f.shape)]


def validate_netcdf_file(file_path: Path, variable_id: str | None = None) -> ValidationResult:
    with NETCDF_LOCK:
        for name in ("netCDF4", "h5netcdf", "xarray"):
            try:
                mod = importlib.import_module(name)
            except (ImportError, OSError):
                continue
            ds: Any = None
            try:
                if name == "xarray":
                    ds = mod.open_dataset(file_path, decode_times=False, decode_cf=False)
                    _check_nc_vars(
                        getattr(ds, "data_vars", {}), variable_id, getattr(ds, "variables", {})
                    )
                else:
                    ds = (mod.Dataset if name == "netCDF4" else mod.File)(str(file_path), mode="r")
                    _check_nc_vars(getattr(ds, "variables", {}), variable_id)
                return _VR("ok")
            except (ValueError, OSError, RuntimeError, IndexError) as exc:
                low = str(exc).lower()
                if isinstance(exc, OSError) and name == "h5netcdf" and "signature" in low:
                    continue
                u = isinstance(exc, PermissionError) or (
                    isinstance(exc, ValueError)
                    and name == "xarray"
                    and any(k in low for k in _XR_NO_BACKEND)
                )
                return _VR("unavailable" if u else "corrupt", str(exc) if u else f"{name}: {exc}")
            except Exception as exc:
                return _VR("unavailable", f"{name}: {exc}")
            finally:
                with contextlib.suppress(Exception):
                    ds and ds.close()
        return _VR(
            "unavailable", "No optional NetCDF reader installed (netCDF4, h5netcdf, xarray)."
        )


def make_command_validator(command: str, *, timeout: float = 30.0) -> FileValidator:
    if not (c := command.strip()) or has_control_chars(c) or not (toks := shlex.split(c)):
        raise ValueError(f"Invalid validation command: {command!r}")

    def _run(p: Path, var: str | None = None) -> ValidationResult:
        p_s, v_s = str(p), var or ""
        argv = []
        for t in toks:
            parts = t.split("{path}")
            argv.append(p_s.join(part.replace("{variable}", v_s) for part in parts))
        if not any("{path}" in t for t in toks):
            argv.append(p_s)
        try:
            proc = run(argv, shell=False, capture_output=True, text=True, timeout=timeout)
        except (FileNotFoundError, PermissionError, TimeoutExpired) as exc:
            msg = (
                f"Timed out after {timeout:.1f}s: {exc}"
                if isinstance(exc, TimeoutExpired)
                else str(exc)
            )
            return _VR("unavailable", msg)
        if proc.returncode == 0:
            return _VR("ok")
        out = f"{(proc.stderr or '')[:16384]}\n{(proc.stdout or '')[:16384]}".strip()
        u = (
            proc.returncode < 0
            or proc.returncode in (125, 126, 127)
            or any(m in out.lower() for m in _CMD_UNAVAIL)
        )
        return _VR("unavailable" if u else "corrupt", out or f"exit {proc.returncode}")

    return _run


def resolve_validator(
    *, validator: FileValidator | None = None, validate_netcdf=False, validate_cmd=None
) -> FileValidator | None:
    return validator or (
        make_command_validator(validate_cmd)
        if validate_cmd
        else (validate_netcdf_file if validate_netcdf else None)
    )
