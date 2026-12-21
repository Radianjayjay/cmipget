from __future__ import annotations

import os
from pathlib import Path, PurePosixPath
from typing import Literal

from pydantic import BaseModel, field_validator, model_validator

from cmipget.core.security import has_control_chars, is_safe_http_url

try:
    import tomllib  # type: ignore[import-not-found]
except ModuleNotFoundError:  # Python 3.10 with tomli dependency
    try:
        import tomli as tomllib  # type: ignore[import-not-found,no-redef]
    except ModuleNotFoundError:
        tomllib = None  # type: ignore[assignment]


def _safe_rel_local_path(local_path: str | None) -> str | None:
    if not local_path:
        return None
    if has_control_chars(local_path) or any(c.isspace() or c in "?#%" for c in local_path):
        return None
    posix = PurePosixPath(local_path.replace("\\", "/"))
    if posix.is_absolute():
        return None
    parts = [p for p in posix.parts if p not in ("", ".")]
    if not parts or any(p == ".." or ":" in p for p in parts):
        return None
    return "/".join(parts)


class MirrorRule(BaseModel):
    """Configurable mirror URL rewrite or base prefix rule."""

    base_url: str | None = None
    match_prefix: str | None = None
    replace_prefix: str | None = None
    priority: Literal["prefer", "fallback"] = "prefer"

    @field_validator("base_url", "match_prefix", "replace_prefix", mode="before")
    @classmethod
    def _strip_optional(cls, val: object) -> str | None:
        if val is None:
            return None
        s = str(val).strip()
        return s or None

    @model_validator(mode="after")
    def _validate_rule(self) -> MirrorRule:
        has_base = self.base_url is not None
        has_rewrite = self.match_prefix is not None or self.replace_prefix is not None
        if not has_base and not has_rewrite:
            raise ValueError(
                "MirrorRule requires either base_url or match_prefix + replace_prefix."
            )
        if has_base and not is_safe_http_url(self.base_url, allow_private=True):
            raise ValueError(f"Unsafe mirror base_url: {self.base_url!r}")
        if has_rewrite:
            if not self.match_prefix or not self.replace_prefix:
                raise ValueError(
                    "MirrorRule rewrite requires both match_prefix and replace_prefix."
                )
            if not is_safe_http_url(self.match_prefix, allow_private=True) or not is_safe_http_url(
                self.replace_prefix, allow_private=True
            ):
                raise ValueError(
                    "MirrorRule prefixes must be valid http(s) URLs without whitespace."
                )
        return self


def parse_mirror_spec(spec: str) -> MirrorRule:
    """Parse CLI/env mirror spec like 'https://mirror/' or 'https://src=>https://dst'."""
    raw = spec.strip()
    if not raw:
        raise ValueError("Empty mirror specification.")
    priority: Literal["prefer", "fallback"] = "prefer"
    if raw.startswith("fallback:"):
        priority = "fallback"
        raw = raw[len("fallback:") :].strip()
    elif raw.startswith("prefer:"):
        priority = "prefer"
        raw = raw[len("prefer:") :].strip()

    if "=>" in raw:
        left, right = raw.split("=>", 1)
        return MirrorRule(
            match_prefix=left.strip(),
            replace_prefix=right.strip(),
            priority=priority,
        )
    return MirrorRule(base_url=raw, priority=priority)


def _default_mirrors_path() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
    return base / "cmipget" / "mirrors.toml"


def _parse_mirrors_toml(cfg: Path) -> list[MirrorRule]:
    if not cfg.is_file():
        return []
    if tomllib is None:
        raise RuntimeError(f"Cannot parse {cfg}: tomllib/tomli unavailable.")

    data = tomllib.loads(cfg.read_text(encoding="utf-8"))
    raw_rules = data.get("mirrors") or []
    if not isinstance(raw_rules, list):
        raise ValueError(f"Invalid 'mirrors' table in {cfg}")

    rules: list[MirrorRule] = []
    for item in raw_rules:
        if not isinstance(item, dict):
            raise ValueError(f"Invalid mirror entry in {cfg}: {item!r}")
        rules.append(
            MirrorRule(
                base_url=item.get("base_url") or item.get("base"),
                match_prefix=item.get("match_prefix"),
                replace_prefix=item.get("replace_prefix"),
                priority=item.get("priority", "prefer"),
            )
        )
    return rules


def load_mirror_rules(
    explicit: list[str] | None = None,
    config_path: Path | None = None,
) -> list[MirrorRule]:
    """Load mirror rules: explicit > explicit config_path > CMIPGET_MIRRORS > default toml."""
    if explicit is not None:
        out: list[MirrorRule] = []
        for s in explicit:
            if not isinstance(s, str) or not s.strip():
                raise ValueError("Empty mirror specification.")
            out.append(parse_mirror_spec(s))
        return out

    if config_path is not None:
        if not config_path.is_file():
            raise FileNotFoundError(f"Mirror config not found: {config_path}")
        return _parse_mirrors_toml(config_path)

    env_val = os.environ.get("CMIPGET_MIRRORS", "").strip()
    if env_val:
        parts = [p.strip() for chunk in env_val.splitlines() for p in chunk.split(",")]
        return [parse_mirror_spec(p) for p in parts if p]

    return _parse_mirrors_toml(_default_mirrors_path())


def _prefix_matches(url: str, prefix: str) -> bool:
    if not url.startswith(prefix):
        return False
    if prefix.endswith("/") or len(url) == len(prefix):
        return True
    return url[len(prefix)] == "/"


def expand_mirror_urls(
    urls: list[str],
    local_path: str | None,
    rules: list[MirrorRule],
) -> list[str]:
    """Expand candidate URLs with prefer/fallback mirrors while enforcing boundary safety."""
    if not rules:
        return list(urls)

    preferred: list[str] = []
    fallback: list[str] = []
    safe_rel = _safe_rel_local_path(local_path)

    for rule in rules:
        target = preferred if rule.priority == "prefer" else fallback
        if rule.match_prefix and rule.replace_prefix:
            for u in urls:
                if _prefix_matches(u, rule.match_prefix):
                    rest = u[len(rule.match_prefix) :].lstrip("/")
                    cand = (
                        f"{rule.replace_prefix.rstrip('/')}/{rest}" if rest else rule.replace_prefix
                    )
                    if is_safe_http_url(cand, allow_private=True):
                        target.append(cand)
        if rule.base_url and safe_rel:
            cand = f"{rule.base_url.rstrip('/')}/{safe_rel}"
            if is_safe_http_url(cand, allow_private=True):
                target.append(cand)

    merged: list[str] = []
    seen: set[str] = set()
    for u in [*preferred, *urls, *fallback]:
        if is_safe_http_url(u, allow_private=True) and u not in seen:
            seen.add(u)
            merged.append(u)
    return merged


def load_local_roots(explicit: list[str] | None = None) -> list[Path]:
    """Resolve local read-only CMIP directories from explicit list or CMIPGET_LOCAL_ROOTS."""
    roots: list[Path] = []
    seen: set[Path] = set()
    if explicit is not None:
        for s in explicit:
            if not isinstance(s, str) or not s.strip():
                raise ValueError("Empty local_root path.")
            p = Path(s.strip()).expanduser().resolve()
            if not p.is_dir():
                raise FileNotFoundError(f"Local root directory not found: {p}")
            if p not in seen:
                seen.add(p)
                roots.append(p)
        return roots

    env_val = os.environ.get("CMIPGET_LOCAL_ROOTS", "").strip()
    if env_val:
        raw_items: list[str] = []
        for chunk in env_val.split(os.pathsep):
            raw_items.extend(p.strip() for p in chunk.split(",") if p.strip())
        for raw in raw_items:
            p = Path(raw).expanduser().resolve()
            if p.is_dir() and p not in seen:
                seen.add(p)
                roots.append(p)
    return roots


def find_in_local_roots(
    roots: list[Path],
    *,
    filename: str,
    local_path: str | None,
    compact_relpath: Path,
) -> Path | None:
    """Locate an existing readable CMIP NetCDF file inside shared read-only directories."""
    if not roots or not filename or "/" in filename or "\\" in filename:
        return None
    if has_control_chars(filename):
        return None

    rel_candidates: list[Path] = []
    safe_drs = _safe_rel_local_path(local_path)
    if safe_drs:
        rel_candidates.append(Path(*safe_drs.split("/")))
    if not compact_relpath.is_absolute():
        rel_candidates.append(compact_relpath)
    rel_candidates.append(Path(filename))

    for root in roots:
        try:
            root_res = root.resolve()
        except (OSError, RuntimeError):
            continue
        for rel in rel_candidates:
            cand = root_res / rel
            try:
                resolved = cand.resolve(strict=True)
                if resolved.is_relative_to(root_res) and resolved.is_file():
                    return resolved
            except (OSError, RuntimeError):
                continue
    return None
