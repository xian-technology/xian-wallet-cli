"""Move an old address to new keys on a network that lists it."""

import asyncio
import sys
from pathlib import Path
from typing import Annotated

import typer
from xian_py.upgrade import (
    MASTER,
    UpgradeError,
    describe,
    find_listed,
    old_wallets,
    upgrade_account,
)

from .accounts_cli import (
    PasswordFile,
    accounts,
    password_for,
    remember_current,
    save_account,
    show_row,
)
from .chain import current_authority
from .domain import WalletError, hybrid_sdk
from .files import read_private_text, write_new
from .permissions import replace_account
from .vault import Account, AccountBackup, seal_keys, secret_file

AUTHORITY, ACTIVE = "authority.json", "active.json"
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


async def run_upgrade(ctx, wallets, folder, password, address, confirm, wait) -> dict:
    node = ctx.obj.node()
    network = await node.identity()
    async with node.client as client:
        wallet = await find_listed(client, wallets, address)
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
    name: Annotated[
        str | None, typer.Argument(help="Account of this wallet. It can send right afterwards.")
    ] = None,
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

    if name and (key_file or address):
        raise WalletError("invalid_options", "Choose an account name or --key-file.")
    entry = ctx.obj.store.read("account", name, AccountBackup) if name else None
    try:
        if entry is None:
            wallets = old_wallets(old_secret(ctx, key_file))
            unsaved = not (out / MASTER).exists()
            password = password_for(ctx, password_file, confirm=unsaved, wallet="New backup")
        else:
            password, address = password_for(ctx, password_file), entry.account.address
            wallets = {address: entry.unlock(password)}
        result = asyncio.run(run_upgrade(ctx, wallets, out, password, address, confirm, wait))
    except UpgradeError as exc:
        raise WalletError(exc.code, str(exc)) from exc
    finish_upgrade(ctx, entry, out, password, result)


def finish_upgrade(ctx, entry: AccountBackup | None, out: Path, password: str, result) -> None:
    if entry is not None and result["status"] == "completed":
        keys = seal_keys(open_active(out / ACTIVE, password), password)
        replace_account(ctx.obj.store, entry, entry.with_keys(keys))
    ctx.obj.emit(result)
    if result["status"] != "completed" and not ctx.obj.as_json:
        typer.echo(AGAIN, err=True)
    raise typer.Exit(EXIT[result["status"]])


def open_active(path: Path, password: str) -> dict:
    """The keys for daily use from an encrypted backup file."""
    from cryptography.exceptions import InvalidTag

    text = read_private_text(path, label="active backup", max_bytes=100_000)
    try:
        backup = hybrid_sdk().decrypt_backup(text, password)
        if backup["role"] != "active":
            raise ValueError
    except (ValueError, KeyError, InvalidTag) as exc:
        raise WalletError("invalid_backup", "Unable to unlock the active backup.") from exc
    return backup


@accounts.command("add-keys")
def add_keys(
    ctx: typer.Context,
    name: str,
    active_backup: Annotated[Path, typer.Option(help="active.json of an upgrade or a key change.")],
    backup_password_file: Annotated[
        Path | None, typer.Option(help="Password of the backup, if it is another one.")
    ] = None,
    password_file: PasswordFile = None,
) -> None:
    """Take new keys of an address into the vault, so that the account signs with them.

    NAME is the account of that address, or a new name for an address that has none here."""
    entries = {
        entry.account.name: entry for entry in ctx.obj.store.entries("account", AccountBackup)
    }
    entry = entries.get(name)
    # Nothing else would show a typo in the password of a new account.
    unchecked = entry is None and backup_password_file is not None
    password = password_for(ctx, password_file, confirm=unchecked)
    other = secret_file(backup_password_file, "password") if backup_password_file else password
    backup = open_active(active_backup, other)
    address = backup["sender"]
    if entry is not None:
        if not entry.signs_for(address):
            raise WalletError("wrong_backup", f"These keys belong to another address: {address}.")
        # The vault has one password for each account.
        entry.check_password(password)
    asyncio.run(require_current(ctx, backup))
    keys = seal_keys(backup, password)
    if entry is None:
        account = Account(name=name, address=address, kind="keys")
        save_account(ctx, AccountBackup(account=account, keys=[keys]))
        return
    renewed = entry.with_keys(keys)
    replace_account(ctx.obj.store, entry, renewed)
    show_row(ctx, renewed)


async def require_current(ctx: typer.Context, backup: dict) -> None:
    """Old keys must not take the place of the ones that sign."""
    node = ctx.obj.node()
    network = await node.identity()
    if network.chain_id != backup["chain_id"]:
        raise WalletError(
            "network_mismatch", f"These keys are for the network {backup['chain_id']}."
        )
    authority = await current_authority(node, network, backup["sender"])
    if authority is None or authority.record != backup["record"]:
        raise WalletError("stale_keys", "The network has other keys for this address.")
    remember_current(ctx, authority)
