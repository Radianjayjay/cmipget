"""Local workspace and offline transfer and scientific reports."""

from __future__ import annotations

import html
import time
from collections import Counter


def render(data: dict, live=False) -> str:
    files = data["files"]
    science = "coverage" in data

    def table(head, rows):
        return (
            "<div><table><thead><tr>"
            + "".join(f"<th>{k}</th>" for k in head.split())
            + (
                "</tr></thead><tbody>"
                + "".join(
                    "<tr>" + "".join(f"<td>{html.escape(str(v))}</td>" for v in row) + "</tr>"
                    for row in rows
                )
                + "</tbody></table></div>"
            )
        )

    refresh = '<meta http-equiv="refresh" content="5">' if live else ""
    page = f"""<!doctype html><html lang="en"><meta charset="utf-8">{refresh}
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>cmipget · Report</title><style>
body{{background:#f4f7fa;color:#12304b;font:15px system-ui;margin:4vw auto;width:min(92%,1120px)}}
div{{overflow:auto;max-height:65vh;background:white;border-radius:14px;margin:1em auto}}
table{{width:100%;text-align:left;border-collapse:collapse}}th,td{{padding:12px;
border-bottom:1px solid #e2edf5;white-space:nowrap}}th{{position:sticky;top:0;background:#dceeed}}
progress{{width:100%;height:18px;accent-color:#007f77}}h1{{letter-spacing:-.04em}}
</style><h1>cmipget · {"Scientific audit" if science else "Transfers"}</h1>"""
    if science:
        page += f"<h2>{html.escape(data['status'])}</h2>"
        page += table(
            "Model Experiments Missing",
            [
                (k, ", ".join(v), ", ".join(data["missing_experiments"].get(k, [])))
                for k, v in data["coverage"].items()
            ],
        )
        if data["mixed_members_or_grids"]:
            page += table("Model Variable Frequency", data["mixed_members_or_grids"])
        return (
            page
            + table(
                "File Member Grid From To Calendar Units Findings",
                [
                    [
                        r["filename"],
                        *(
                            r.get(k, "")
                            for k in ("member", "grid", "start", "end", "calendar", "units")
                        ),
                        " · ".join(r["issues"]) or "OK",
                    ]
                    for r in files
                ],
            )
            + "</html>"
        )
    done = sum(data["states"].get(k, 0) for k in ("VERIFIED", "COMPLETE"))
    page += f"<h2>{done} / {len(files)} completed</h2>"
    page += f'<progress aria-label="Files" value="{done}" max="{max(1, len(files))}"></progress>'
    if data["eta_seconds"]:
        page += f"<p>ETA based on last hour: {data['eta_seconds'] / 3600:.1f} h</p>"
    page += table("Status Files", data["states"].items())
    if data["streams"]:
        page += table(
            "File Host Active_range",
            [(x["filename"], x["host"], x["span"]) for x in data["streams"]],
        )
    page += table(
        "Window Network_MB/s Completed_MB/s",
        [
            (label, f"{v['network_bps'] / 1e6:.3f}", f"{v['effective_bps'] / 1e6:.3f}")
            for label, v in zip(("5 min", "1 h", "24 h"), data["rates"].values(), strict=True)
        ],
    )
    page += table(
        "Model Experiment Status Files",
        [
            (*key, n)
            for key, n in Counter((r["model"], r["experiment"], r["state"]) for r in files).items()
        ],
    )
    page += table(
        "Host Status Files",
        [
            (*key, n)
            for key, n in Counter((r["host"], r["state"]) for r in files if r["host"]).items()
        ],
    )
    page += table(
        "File State Host MB_received MB_reused Error Retry_in",
        [
            (
                r["filename"],
                r["state"],
                r["host"] or "–",
                round((r["received"] + r["active"]) / 1e6, 2),
                round(r["reused"] / 1e6, 2),
                r["error"] or "–",
                f"{max(0, int(r['retry'] - time.time()))} s" if r["retry"] else "–",
            )
            for r in sorted(files, key=lambda x: x["state"] in ("VERIFIED", "COMPLETE"))
        ],
    )
    return page + "</html>"
