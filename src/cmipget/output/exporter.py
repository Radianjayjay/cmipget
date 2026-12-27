from __future__ import annotations

import csv
import io
import os
import re
import shlex
from pathlib import Path

from cmipget.core.security import has_control_chars, is_safe_http_url
from cmipget.core.storage import _atomic_write_bytes
from cmipget.models import DownloadPlan, ExportFormat

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_OPENDAP_RE = re.compile(r"^(https?://[^/]+.*?/thredds)/fileServer/(.+\.nc4?(?:\?[^#\s]*)?)$")
_WGET_HEADER = (
    "#!/usr/bin/env bash\nset -euo pipefail\n_verify_sha256() {\n"
    '  local e="$1" f="$2" a=""\n'
    "  if command -v sha256sum >/dev/null 2>&1; then a=$(sha256sum -- \"$f\" | awk '{print $1}')\n"
    "  elif command -v shasum >/dev/null 2>&1; then\n"
    "    a=$(shasum -a 256 -- \"$f\" | awk '{print $1}')\n"
    '  else echo "No sha256sum or shasum found" >&2; return 1; fi\n'
    '  [ "$a" = "$e" ] || { echo "SHA-256 mismatch: $f" >&2; return 1; }\n}\n'
)


def _v(ok: bool, msg: str, val: str) -> str:
    if not ok:
        raise ValueError(f"{msg}: {val!r}")
    return val


def _vurl(u: str) -> str:
    return _v(is_safe_http_url(u, allow_private=True), "Unsafe URL in export plan", u)


def _vpath(t: str) -> str:
    return _v(not has_control_chars(t), "Unsafe control characters in export path", t)


def _vsha(s: str) -> str:
    return _v(bool(_SHA256_RE.fullmatch(s)), "Invalid SHA-256 digest in export plan", s).lower()


def _wget_block(f) -> str:
    d = Path(_vpath(f.dest_path))
    qd, qp, qf, qu = (
        shlex.quote(x) for x in (str(d.parent), f"{d}.part", str(d), _vurl(f.urls[0]))
    )
    if f.sha256:
        s = _vsha(f.sha256)
        return (
            f"mkdir -p -- {qd}\n"
            f"if [ -f {qf} ] && [ ! -L {qf} ] && _verify_sha256 {s} {qf} 2>/dev/null; then :; "
            f"else\n"
            f"[ ! -L {qp} ] && {{ [ ! -e {qp} ] || [ -f {qp} ]; }} || "
            f'{{ echo "Unsafe partial file" >&2; exit 1; }}\nwget -c -O {qp} -- {qu}\n'
            f"_verify_sha256 {s} {qp} || {{ wget -O {qp} -- {qu} && _verify_sha256 {s} {qp}; }}\n"
            f"mv -f -- {qp} {qf}\nfi"
        )
    sz = (
        ""
        if f.size_bytes is None
        else (
            f'[ "$(wc -c < "$tmp")" -eq {f.size_bytes} ] || '
            '{ echo "Size mismatch" >&2; exit 1; }\n'
        )
    )
    return (
        f"mkdir -p -- {qd}\ntmp=$(mktemp {qp}.XXXXXXXX)\ntrap 'rm -f -- \"$tmp\"' EXIT\n"
        f'wget -O "$tmp" -- {qu}\n{sz}mv -f -- "$tmp" {qf}\ntrap - EXIT'
    )


def _csv_body(pending) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["url", "sha256", "size_bytes", "dest_path"])
    for f in pending:
        if (dt := _vpath(f.dest_path)).lstrip().startswith(("=", "+", "-", "@")):
            raise ValueError("Unsafe spreadsheet path")
        w.writerow([_vurl(f.urls[0]), _vsha(f.sha256) if f.sha256 else "", f.size_bytes, dt])
    return buf.getvalue()


def export_plan(
    plan: DownloadPlan,
    fmt: ExportFormat,
    output_path: str | Path | None = None,
    *,
    batch_size: int | None = None,
    overwrite: bool = True,
) -> str:
    plan.check_coverage()
    pending = [f for f in plan.files if f.status == "download" and f.urls]
    if fmt in ("csv", "idm") and any(f.status == "download" and not f.urls for f in plan.files):
        raise ValueError("CSV and IDM require a URL for every pending file")
    if fmt == "idm" and batch_size is None and output_path:
        batch_size = 100
    if batch_size is not None:
        if (
            not output_path
            or batch_size < 1
            or fmt not in ("csv", "idm", "urls", "aria2c", "wget")
            or (fmt == "idm" and batch_size > 100)
        ):
            raise ValueError("Invalid batch export options (check batch_size, format, --out-file)")
        base, batches = Path(output_path).expanduser(), {}
        for i in range(0, len(pending), batch_size):
            part = plan.model_copy(update={"files": pending[i : i + batch_size]})
            out = base.with_name(f"{base.stem}-{i // batch_size + 1:03d}{base.suffix}")
            batches[out] = export_plan(part, "urls" if fmt == "idm" else fmt)
            if fmt == "idm":
                batches[out.with_name(out.name + ".csv")] = export_plan(part, "csv")
        if any(p.exists() or p.is_symlink() for p in batches):
            raise ValueError("Batch output already exists")
        base.parent.mkdir(parents=True, exist_ok=True)
        mode = 0o700 if fmt == "wget" else 0o600
        for path, data in batches.items():
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, mode)
            with os.fdopen(fd, "w", encoding="utf8", newline="") as fh:
                fh.write(data)
        return "\n".join(map(str, batches))
    if fmt == "csv":
        content = _csv_body(pending)
    elif fmt in ("urls", "idm", "globus"):
        src = plan.globus_urls if fmt == "globus" else [f.urls[0] for f in pending]
        content = "\n".join(map(_vurl, src))
    elif fmt == "opendap":
        content = "\n".join(
            dict.fromkeys(
                d
                for f in pending
                if (
                    d := next(
                        (
                            _vurl(f"{m[1]}/dodsC/{m[2]}")
                            for u in f.urls
                            if (m := _OPENDAP_RE.match(u))
                        ),
                        None,
                    )
                )
            )
        )
    elif fmt == "kerchunk":
        content = "\n".join(dict.fromkeys(map(_vurl, plan.kerchunk_urls)))
    elif fmt == "aria2c":
        content = "\n".join(
            ln
            for f in pending
            for d in [Path(f.dest_path)]
            for ln in (
                "\t".join(map(_vurl, f.urls)),
                f"  dir={_vpath(str(d.parent))}",
                f"  out={_vpath(d.name)}",
                *([f"  checksum=sha-256={_vsha(f.sha256)}"] if f.sha256 else ()),
            )
        )
    elif fmt == "wget":
        content = "\n".join([_WGET_HEADER, *(_wget_block(f) for f in pending)])
    else:
        raise ValueError(f"Unsupported export format: {fmt}")
    content = content + ("\n" if content and not content.endswith("\n") else "")
    if output_path is not None:
        dest = Path(output_path).expanduser()
        raw_bytes = content.encode("utf-8")
        if overwrite:
            _atomic_write_bytes(dest, raw_bytes, executable=(fmt == "wget"))
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            mode = 0o700 if fmt == "wget" else 0o600
            try:
                fd = os.open(dest, flags, mode)
            except FileExistsError as exc:
                raise ValueError(
                    f"Output file already exists: {dest} (pass overwrite=True to replace)"
                ) from exc
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw_bytes)
    return content
