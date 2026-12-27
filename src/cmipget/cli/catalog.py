"""CLI commands for D01–D07 catalog cache, CV sync, offline query, and subscriptions."""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

import typer

from cmipget.cli import common as c
from cmipget.discovery.catalog import (
    SubscriptionStore,
    diff_snapshots,
    load_cv,
    query_offline_cache,
    sync_cv,
)
from cmipget.models import SingleProject

catalog_app = typer.Typer(no_args_is_help=True, help="Catalog cache, CV sync, and subscriptions.")
c.app.add_typer(catalog_app, name="catalog")


@c.cmd(catalog_app, "sync-cv", opts=("project", "proxy", "json_out"))
def sync_cv_cmd(**kw: Any) -> Any:
    """Sync official WCRP Controlled Vocabulary metadata for CMIP7 or CMIP6."""
    if kw["project"] == "all":
        raise ValueError("Choose -p cmip7 or -p cmip6 for CV commands.")
    proj: SingleProject = kw["project"]
    rec = asyncio.run(sync_cv(proj, proxy=kw["proxy"]))
    if kw["json_out"]:
        return rec
    typer.echo(f"Synced {proj} CV ({rec['cv_version']}) · {len(rec['terms'])} fields")


@c.cmd(catalog_app, "cv", opts=("project", "json_out"))
def show_cv_cmd(**kw: Any) -> Any:
    """Inspect cached Controlled Vocabulary provenance and term counts."""
    if kw["project"] == "all":
        raise ValueError("Choose -p cmip7 or -p cmip6 for CV commands.")
    proj: SingleProject = kw["project"]
    rec = load_cv(proj)
    if rec is None:
        raise FileNotFoundError(
            f"No cached CV for {proj}. Run `cmipget catalog sync-cv -p {proj}`."
        )
    if kw["json_out"]:
        return rec
    typer.echo(f"{proj} CV ({rec['cv_version']}) synced {rec['synced_at']}")


@c.cmd(catalog_app, "offline", opts=(*c.SEARCH_OPTS, "json_out"))
def offline_cmd(**kw: Any) -> Any:
    """Query locally cached catalog snapshots without network access."""
    res = query_offline_cache(c.build_query(kw, json_out=kw["json_out"]))
    if kw["json_out"]:
        return res
    typer.echo(
        f"Offline cache: {res['returned']}/{res['total_matched']} datasets "
        f"({len(res['coverage'])} snapshots; online downloadability not verified)"
    )


@c.cmd(catalog_app, "refresh", opts=(*c.SEARCH_OPTS, "node", "proxy", "json_out"))
def refresh_cmd(**kw: Any) -> Any:
    """Refresh local catalog snapshot and report incremental changes against previous snapshot."""
    q = c.build_query(kw, json_out=kw["json_out"])

    async def _run() -> dict[str, Any]:
        async with c.client_from(kw) as client:
            return await client.cached_search(q, refresh=True)

    snap = asyncio.run(_run())
    diff = diff_snapshots(snap["previous"], snap) if snap.get("previous") else None
    out = {**{k: v for k, v in snap.items() if k != "previous"}, "diff": diff}
    if kw["json_out"]:
        return out
    typer.echo(f"Snapshot {snap['project']} ({snap['returned']}/{snap['total_matched']})")


@c.cmd(catalog_app, "subscribe", opts=(*c.SEARCH_OPTS, "json_out"))
def subscribe_cmd(
    name: Annotated[str, typer.Argument(help="Subscription name.")],
    **kw: Any,
) -> Any:
    """Register a notify-only dataset subscription (never auto-downloads)."""
    entry = SubscriptionStore().add(name, c.build_query(kw, json_out=kw["json_out"]))
    if kw["json_out"]:
        return entry
    typer.echo(f"Subscribed '{entry['name']}' (notify-only, auto_download=False)")


@c.cmd(catalog_app, "subscriptions", opts=("json_out",))
def list_subs_cmd(**kw: Any) -> Any:
    """List registered dataset subscriptions."""
    subs = SubscriptionStore().list()
    if kw["json_out"]:
        return subs
    typer.echo(f"{len(subs)} subscriptions")


@c.cmd(catalog_app, "check-subscriptions", opts=("node", "proxy", "json_out"))
def check_subs_cmd(
    name: Annotated[list[str] | None, typer.Option("--name")] = None,
    **kw: Any,
) -> Any:
    """Check subscriptions for newly published datasets without downloading."""

    async def _run() -> list[dict[str, Any]]:
        async with c.client_from(kw) as client:
            return await client.check_subscriptions(names=name or None)

    rep = asyncio.run(_run())
    if kw["json_out"]:
        return rep
    for item in rep:
        typer.echo(f"{item['name']}: {item['new_count']} new datasets")
