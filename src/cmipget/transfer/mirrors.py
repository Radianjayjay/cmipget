from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, field_validator, model_validator

from cmipget.core.paths import safe_rel_path
from cmipget.core.security import has_control_chars, is_safe_http_url

try:
    import tomllib  # type: ignore[import-not-found]
except ModuleNotFoundError:
    try:
        import tomli as tomllib  # type: ignore[import-not-found,no-redef]
    except ModuleNotFoundError:
        tomllib = None  # type: ignore[assignment]

def _safe(u: str) -> bool: return is_safe_http_url(u, allow_private=True)  # noqa: E701

class MirrorRule(BaseModel):
    base_url: str | None = None
    match_prefix: str | None = None
    replace_prefix: str | None = None
    priority: Literal["prefer", "fallback"] = "prefer"
    @field_validator("base_url", "match_prefix", "replace_prefix", mode="before")
    @classmethod
    def _strip(cls, v: object) -> str | None:
        return (str(v).strip() or None) if v is not None else None
    @model_validator(mode="after")
    def _validate(self) -> MirrorRule:
        rw = self.match_prefix is not None or self.replace_prefix is not None
        if self.base_url is None and not rw:
            raise ValueError("MirrorRule requires base_url or match_prefix + replace_prefix.")
        if self.base_url is not None and not _safe(self.base_url):
            raise ValueError(f"Unsafe mirror base_url: {self.base_url!r}")
        if rw and not (self.match_prefix and self.replace_prefix):
            raise ValueError("MirrorRule requires both match_prefix and replace_prefix.")
        if rw and not (_safe(self.match_prefix or "") and _safe(self.replace_prefix or "")):
            raise ValueError("MirrorRule prefixes must be valid http(s) URLs.")
        return self

def parse_mirror_spec(spec: str) -> MirrorRule:
    if not (raw := spec.strip()):
        raise ValueError("Empty mirror specification.")
    prio: Literal["prefer", "fallback"] = "prefer"
    for pfx in ("fallback:", "prefer:"):
        if raw.startswith(pfx):
            prio, raw = pfx[:-1], raw[len(pfx) :].strip()  # type: ignore[assignment]
            break
    if "=>" in raw:
        a, b = raw.split("=>", 1)
        return MirrorRule(match_prefix=a.strip(), replace_prefix=b.strip(), priority=prio)
    return MirrorRule(base_url=raw, priority=prio)

def _parse_mirrors_toml(cfg: Path) -> list[MirrorRule]:
    if not cfg.is_file():
        return []
    if tomllib is None:
        raise RuntimeError(f"Cannot parse {cfg}: tomllib/tomli unavailable.")
    raw = tomllib.loads(cfg.read_text(encoding="utf-8")).get("mirrors") or []
    if not isinstance(raw, list) or any(not isinstance(x, dict) for x in raw):
        raise ValueError(f"Invalid 'mirrors' table in {cfg}")
    return [MirrorRule(
        base_url=x.get("base_url") or x.get("base"), match_prefix=x.get("match_prefix"),
        replace_prefix=x.get("replace_prefix"), priority=x.get("priority", "prefer"),
    ) for x in raw]

def load_mirror_rules(
    explicit: list[str] | None = None, config_path: Path | None = None
) -> list[MirrorRule]:
    if explicit is not None:
        if any(not isinstance(s, str) or not s.strip() for s in explicit):
            raise ValueError("Empty mirror specification.")
        return [parse_mirror_spec(s) for s in explicit]
    if config_path is not None:
        if not config_path.is_file():
            raise FileNotFoundError(f"Mirror config not found: {config_path}")
        return _parse_mirrors_toml(config_path)
    if ev := os.environ.get("CMIPGET_MIRRORS", "").strip():
        return [
            parse_mirror_spec(p.strip())
            for c in ev.splitlines() for p in c.split(",") if p.strip()
        ]
    xdg = os.environ.get("XDG_CONFIG_HOME")
    return _parse_mirrors_toml(
        (Path(xdg).expanduser() if xdg else Path.home() / ".config") / "cmipget" / "mirrors.toml"
    )

def expand_mirror_urls(
    urls: list[str], local_path: str | None, rules: list[MirrorRule]
) -> list[str]:
    if not rules:
        return list(urls)
    pref, fb = [], []
    rel = safe_rel_path(local_path, strict=True) if local_path else None
    srel = rel.as_posix() if rel is not None else None
    for rule in rules:
        dst = pref if rule.priority == "prefer" else fb
        if (pfx := rule.match_prefix) and (rep := rule.replace_prefix):
            for u in urls:
                if u.startswith(pfx) and (
                    pfx.endswith("/") or len(u) == len(pfx) or u[len(pfx)] == "/"
                ):
                    rest = u[len(pfx) :].lstrip("/")
                    if _safe(cand := f"{rep.rstrip('/')}/{rest}" if rest else rep):
                        dst.append(cand)
        if rule.base_url and srel and _safe(cand := f"{rule.base_url.rstrip('/')}/{srel}"):
            dst.append(cand)
    return list(dict.fromkeys(u for u in (*pref, *urls, *fb) if _safe(u)))

def load_local_roots(explicit: list[str] | None = None) -> list[Path]:
    roots: list[Path] = []
    if explicit is not None:
        for s in explicit:
            if not isinstance(s, str) or not s.strip():
                raise ValueError("Empty local_root path.")
            if not (p := Path(s.strip()).expanduser().resolve()).is_dir():
                raise FileNotFoundError(f"Local root directory not found: {p}")
            roots.append(p)
    elif ev := os.environ.get("CMIPGET_LOCAL_ROOTS", "").strip():
        roots = [
            p for c in ev.split(os.pathsep) for r in c.split(",")
            if r.strip() and (p := Path(r.strip()).expanduser().resolve()).is_dir()
        ]
    return list(dict.fromkeys(roots))

def find_in_local_roots(
    roots: list[Path], *, filename: str, local_path: str | None, compact_relpath: Path
) -> Path | None:
    if (not roots or not filename or "/" in filename
            or "\\" in filename or has_control_chars(filename)):
        return None
    rels = [r for r in (safe_rel_path(local_path, strict=True),) if r is not None]
    if not compact_relpath.is_absolute():
        rels.append(compact_relpath)
    rels.append(Path(filename))
    for root in roots:
        root_res: Path | None = None
        for rel in rels:
            try:
                if not (cand := root / rel).is_file():
                    continue
                root_res = root_res or root.resolve()
                res = cand.resolve(strict=True)
                if res.is_relative_to(root_res) and res.is_file():
                    return res
            except (OSError, RuntimeError):
                continue
    return None
