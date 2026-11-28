from __future__ import annotations

import os
import re
import shlex
import tempfile
from pathlib import Path

from cmipget.models import DownloadPlan, ExportFormat
from cmipget.sources import has_control_chars, is_safe_http_url

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_THREDDS_OPENDAP_RE = re.compile(
    r"^(https?://[^/]+.*?/thredds)/fileServer/(.+\.nc4?(?:\?[^#\s]*)?)$"
)


def _validate_url(url: str) -> str:
    if not is_safe_http_url(url, allow_private=True):
        raise ValueError(f"Unsafe URL in export plan: {url!r}")
    return url


def _validate_path_text(text: str) -> str:
    if has_control_chars(text):
        raise ValueError(f"Unsafe control characters in export path: {text!r}")
    return text


def _validate_sha256(sha: str) -> str:
    if not _SHA256_RE.fullmatch(sha):
        raise ValueError(f"Invalid SHA-256 digest in export plan: {sha!r}")
    return sha.lower()


def _to_opendap_url(url: str) -> str | None:
    m = _THREDDS_OPENDAP_RE.match(url)
    if not m:
        return None
    cand = f"{m.group(1)}/dodsC/{m.group(2)}"
    return _validate_url(cand)


def export_plan(
    plan: DownloadPlan,
    fmt: ExportFormat,
    output_path: str | Path | None = None,
) -> str:
    """Render a DownloadPlan as urls, aria2c, wget, globus, opendap, or kerchunk."""
    pending = [f for f in plan.files if f.status == "download" and f.urls]

    if fmt == "urls":
        content = "\n".join(_validate_url(f.urls[0]) for f in pending)
    elif fmt == "opendap":
        dods_urls: list[str] = []
        seen: set[str] = set()
        for f in pending:
            for u in f.urls:
                d = _to_opendap_url(u)
                if d and d not in seen:
                    seen.add(d)
                    dods_urls.append(d)
                    break
        content = "\n".join(dods_urls)
    elif fmt == "kerchunk":
        kurls: list[str] = []
        seen_k: set[str] = set()
        for u in plan.kerchunk_urls:
            vu = _validate_url(u)
            if vu not in seen_k:
                seen_k.add(vu)
                kurls.append(vu)
        content = "\n".join(kurls)
    elif fmt == "aria2c":
        lines: list[str] = []
        for f in pending:
            dest = Path(f.dest_path)
            urls = [_validate_url(u) for u in f.urls]
            parent = _validate_path_text(str(dest.parent))
            name = _validate_path_text(dest.name)
            lines.append("\t".join(urls))
            lines.append(f"  dir={parent}")
            lines.append(f"  out={name}")
            if f.sha256:
                lines.append(f"  checksum=sha-256={_validate_sha256(f.sha256)}")
        content = "\n".join(lines)
    elif fmt == "wget":
        lines = [
            "#!/usr/bin/env bash",
            "set -euo pipefail",
            "",
            "_verify_sha256() {",
            '  local expected="$1" file="$2" actual=""',
            "  if command -v sha256sum >/dev/null 2>&1; then",
            '    actual=$(sha256sum -- "$file" | awk \'{print $1}\')',
            "  elif command -v shasum >/dev/null 2>&1; then",
            '    actual=$(shasum -a 256 -- "$file" | awk \'{print $1}\')',
            "  else",
            '    echo "No sha256sum or shasum found" >&2; return 1',
            "  fi",
            '  [ "$actual" = "$expected" ] || { echo "SHA-256 mismatch: $file" >&2; return 1; }',
            "}",
            "",
        ]
        for f in pending:
            dest = Path(f.dest_path)
            _validate_path_text(str(dest))
            q_dir = shlex.quote(str(dest.parent))
            q_dest = shlex.quote(str(dest))
            q_part = shlex.quote(f"{dest}.part")
            q_url = shlex.quote(_validate_url(f.urls[0]))
            lines.append(f"mkdir -p -- {q_dir}")
            lines.append(f"wget -c -O {q_part} -- {q_url}")
            if f.sha256:
                sha = _validate_sha256(f.sha256)
                lines.append(f"_verify_sha256 {shlex.quote(sha)} {q_part}")
            lines.append(f"mv -f -- {q_part} {q_dest}")
        content = "\n".join(lines)
    elif fmt == "globus":
        content = "\n".join(_validate_url(u) for u in plan.globus_urls)
    else:
        raise ValueError(f"Unsupported export format: {fmt}")

    if content and not content.endswith("\n"):
        content += "\n"

    if output_path is not None:
        raw_out = Path(output_path).expanduser()
        if raw_out.is_symlink():
            raise ValueError(f"Refusing to write export over symlink: {raw_out}")
        out = raw_out.resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=out.parent,
                prefix=f".{out.name}.",
                suffix=".tmp",
                delete=False,
                mode="w",
                encoding="utf-8",
            ) as fh:
                tmp_path = Path(fh.name)
                fh.write(content)
            if fmt == "wget":
                mode = tmp_path.stat().st_mode
                os.chmod(tmp_path, mode | ((mode & 0o444) >> 2) | 0o100)
            os.replace(tmp_path, out)
            tmp_path = None
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)

    return content
