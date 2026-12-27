"""Move an old address to new keys on a network that lists it."""

import asyncio
import sys
from pathlib import Path
from typing import Annotated

import typer
from xian_py.upgrade import UpgradeError, describe, find_listed, old_wallets, upgrade_account

from .accounts_cli import PasswordFile, accounts, password_for, remember_current
from .chain import current_authority
from .domain import WalletError
from .files import write_new
from .vault import secret_file

AUTHORITY = "authority.json"
EXIT = {"completed": 0, "pending": 3, "saved": 4}
AGAIN = "Run the same command again to go on. It uses the keys in this folder."


def old_secret(ctx: typer.Context, path: Path | None) -> str:
    if path is not None:
        return secret_file(path, "old key or recovery phrase")
    if ctx.obj.as_json or not (sys.stdin.isatty() and sys.stderr.isatty()):
        raise WalletError("key_required", "Use --key-file with an owner-only file.")
    return typer.prompt("Old private key or recovery phrase", hide_input=True, err=True)


def save_authority(ctx: typer.Context, authority, folder: Path) -> None:
    """The committed public record that the wallet needs beside the active backup."""
    remember_current(ctx, authority)
    if not (folder / AUTHORITY).exists():
        write_new(folder / AUTHORITY, authority.model_dump_json() + "\n")


async def run_upgrade(ctx, secret, folder, password, address, confirm, wait) -> dict:
    node = ctx.obj.node()
    network = await node.identity()
    async with node.client as client:
        wallet = await find_listed(client, old_wallets(secret), address)
        result = await upgrade_account(
            client,
            wallet,
            folder,
            password,
            chain_id=network.chain_id,
            confirm=confirm,
            timeout_seconds=wait,
        )
    if result["status"] == "completed":
        authority = await current_authority(node, network, wallet.public_key)
        save_authority(ctx, authority, folder)
    return result


@accounts.command()
def upgrade(
    ctx: typer.Context,
    out: Annotated[Path, typer.Option(help="Folder for the new keys. Keep it.")],
    key_file: Annotated[
        Path | None,
        typer.Option(help="Owner-only file with the old private key or recovery phrase."),
    ] = None,
    address: Annotated[
        str | None, typer.Option(help="Which old address, if a phrase has several.")
    ] = None,
    password_file: PasswordFile = None,
    yes: Annotated[bool, typer.Option("--yes", help="Send without asking.")] = False,
    wait: Annotated[float, typer.Option(min=1, max=600)] = 60,
) -> None:
    """Move an old XIAN address to new keys. It can stop at any point and go on later."""
    if ctx.obj.as_json and not yes:
        raise WalletError("confirmation_required", "Add --yes to confirm the upgrade.")

    def confirm(plan: dict) -> bool:
        if yes:
            return True
        typer.echo(describe(plan), err=True)
        return typer.confirm("Have you copied the file, and send the upgrade now?", err=True)

    secret = old_secret(ctx, key_file)
    password = password_for(ctx, password_file, confirm=not out.exists(), wallet="New backup")
    try:
        result = asyncio.run(run_upgrade(ctx, secret, out, password, address, confirm, wait))
    except UpgradeError as exc:
        raise WalletError(exc.code, str(exc)) from exc
    ctx.obj.emit(result)
    if result["status"] != "completed" and not ctx.obj.as_json:
        typer.echo(AGAIN, err=True)
    raise typer.Exit(EXIT[result["status"]])
