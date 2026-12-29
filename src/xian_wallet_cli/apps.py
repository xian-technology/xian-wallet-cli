"""The apps for Xian that have a website, the same list as in the other wallets."""

import asyncio
import json
from importlib.resources import files

import typer

from .profiles import selected_profile

# Written by scripts/sync-apps.mjs; the list itself is in xian-js.
LISTED = json.loads(files(__package__).joinpath("apps.json").read_text("utf-8"))


def apps_on(chain_id: str) -> list[dict]:
    """An app without an address on a network is not there."""
    addresses = LISTED["addresses"].get(chain_id, {})
    return [
        {key: app[key] for key in ("name", "about")}
        | {"url": addresses[app["id"]], "for_developers": app["for_developers"]}
        for app in LISTED["apps"]
        if app["id"] in addresses
    ]


def chain_of(output) -> str:
    profile = selected_profile(output.store, output.rpc_url, output.network)
    network = profile.network if profile else asyncio.run(output.node().identity())
    return network.chain_id


def show_apps(ctx: typer.Context) -> None:
    """List the apps of the network and their addresses."""
    chain_id = chain_of(ctx.obj)
    found = apps_on(chain_id)
    if ctx.obj.as_json:
        return ctx.obj.emit({"chain_id": chain_id, "apps": found})
    if not found:
        return typer.echo("No apps on this network yet.")
    name, about = (max(len(app[key]) for app in found) for key in ("name", "about"))
    for title, for_developers in (("Xian apps", False), ("For developers", True)):
        group = [app for app in found if app["for_developers"] is for_developers]
        if group:
            typer.echo(title)
        for app in group:
            typer.echo(f"  {app['name']:{name}}  {app['about']:{about}}  {app['url']}")
