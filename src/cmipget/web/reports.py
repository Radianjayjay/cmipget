"""Local workspace and offline transfer and scientific reports."""

from __future__ import annotations

import html
import time
from collections import Counter

_CSS = (
    "body{background:#f4f7fa;color:#12304b;font:15px system-ui;margin:4vw auto;"
    "width:min(92%,1120px)}"
    "div{overflow:auto;max-height:65vh;background:white;border-radius:14px;margin:1em auto}"
    "table{width:100%;text-align:left;border-collapse:collapse}"
    "th,td{padding:12px;border-bottom:1px solid #e2edf5;white-space:nowrap}"
    "th{position:sticky;top:0;background:#dceeed}"
    "progress{width:100%;height:18px;accent-color:#007f77}h1{letter-spacing:-.04em}"
)


def _table(head: str, rows) -> str:
    ths = "".join(f"<th>{k}</th>" for k in head.split())
    trs = "".join(
        "<tr>" + "".join(f"<td>{html.escape(str(v))}</td>" for v in row) + "</tr>" for row in rows
    )
    return f"<div><table><thead><tr>{ths}</tr></thead><tbody>{trs}</tbody></table></div>"


def render(data: dict, live=False) -> str:
    files, science = data["files"], "coverage" in data
    refresh = '<meta http-equiv="refresh" content="5">' if live else ""
    parts = [
        f'<!doctype html><html lang="en"><meta charset="utf-8">{refresh}'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>cmipget · Report</title><style>{_CSS}</style>"
        f'<h1>cmipget · {"Scientific audit" if science else "Transfers"}</h1>'
    ]
    if science:
        miss, cols = data["missing_experiments"], "member grid start end calendar units".split()
        cov = [(k, ", ".join(v), ", ".join(miss.get(k, []))) for k, v in data["coverage"].items()]
        rows = [
            [r["filename"], *(r.get(k, "") for k in cols), " · ".join(r["issues"]) or "OK"]
            for r in files
        ]
        parts.append(f"<h2>{html.escape(data['status'])}</h2>")
        parts.append(_table("Model Experiments Missing", cov))
        if data["mixed_members_or_grids"]:
            parts.append(_table("Model Variable Frequency", data["mixed_members_or_grids"]))
        return "".join(parts) + _table(
            "File Member Grid From To Calendar Units Findings", rows
        ) + "</html>"

    done = sum(data["states"].get(k, 0) for k in ("VERIFIED", "COMPLETE"))
    parts.append(
        f'<h2>{done} / {len(files)} completed</h2>'
        f'<progress aria-label="Files" value="{done}" max="{max(1, len(files))}"></progress>'
    )
    if data["eta_seconds"]:
        parts.append(f"<p>ETA based on last hour: {data['eta_seconds'] / 3600:.1f} h</p>")
    parts.append(_table("Status Files", data["states"].items()))
    if data["streams"]:
        srows = [(x["filename"], x["host"], x["span"]) for x in data["streams"]]
        parts.append(_table("File Host Active_range", srows))
    rates = [
        (lbl, f"{v['network_bps'] / 1e6:.3f}", f"{v['effective_bps'] / 1e6:.3f}")
        for lbl, v in zip(("5 min", "1 h", "24 h"), data["rates"].values(), strict=True)
    ]
    now = time.time()
    by_m = Counter((r["model"], r["experiment"], r["state"]) for r in files)
    by_h = Counter((r["host"], r["state"]) for r in files if r["host"])
    file_rows = [
        (r["filename"], r["state"], r["host"] or "–", round((r["received"] + r["active"]) / 1e6, 2),
         round(r["reused"] / 1e6, 2), r["error"] or "–",
         f"{max(0, int(r['retry'] - now))} s" if r["retry"] else "–")
        for r in sorted(files, key=lambda x: x["state"] in ("VERIFIED", "COMPLETE"))
    ]
    parts += [
        _table("Window Network_MB/s Completed_MB/s", rates),
        _table("Model Experiment Status Files", [(*k, n) for k, n in by_m.items()]),
        _table("Host Status Files", [(*k, n) for k, n in by_h.items()]),
        _table("File State Host MB_received MB_reused Error Retry_in", file_rows),
    ]
    return "".join(parts) + "</html>"
