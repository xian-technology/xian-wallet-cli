"""Account management and the receive workflow."""

import asyncio
import sys
from pathlib import Path
from typing import Annotated, Literal

import typer
from rich.console import Console

from .activity import check_receive_address, remember_authority
from .domain import AccountAuthority, WalletError, hybrid_sdk
from .files import load_document, write_new
from .permissions import replace_account
from .presentation import address_qr
from .vault import Account, AccountBackup, new_mnemonic, seal_account, secret_file

accounts = typer.Typer(no_args_is_help=True, help="Create, restore, back up or watch accounts.")
PasswordFile = Annotated[Path | None, typer.Option(help="Owner-only password file for the signer.")]
Index = Annotated[int, typer.Option(min=0, max=2**32 - 1)]


def password_for(
    ctx: typer.Context, path: Path | None, *, confirm: bool = False, wallet: str = "Vault"
) -> str:
    if path is not None:
        return secret_file(path, "password")
    if ctx.obj.as_json or not (sys.stdin.isatty() and sys.stderr.isatty()):
        raise WalletError("password_required", "Use an owner-only password file in headless mode.")
    return typer.prompt(
        f"{wallet} password", hide_input=True, confirmation_prompt=confirm, err=True
    )


def save_account(ctx: typer.Context, backup: AccountBackup) -> None:
    ctx.obj.store.add("account", backup.account.name, backup)
    ctx.obj.emit(backup.account.model_dump())


@accounts.command()
def create(ctx: typer.Context, name: str, password_file: PasswordFile = None) -> None:
    """Create an encrypted mnemonic account."""
    password = password_for(ctx, password_file, confirm=True)
    save_account(ctx, seal_account(name, "mnemonic", new_mnemonic(), password, index=0))


@accounts.command()
def restore(
    ctx: typer.Context,
    name: str,
    mnemonic_file: Annotated[Path, typer.Option(help="Owner-only BIP39 recovery phrase file.")],
    password_file: PasswordFile = None,
    index: Index = 0,
) -> None:
    """Restore the same indexed address as the browser and mobile wallets."""
    password = password_for(ctx, password_file, confirm=True)
    phrase = secret_file(mnemonic_file, "recovery phrase")
    save_account(
        ctx, seal_account(name, "mnemonic", " ".join(phrase.split()), password, index=index)
    )


@accounts.command("import-key")
def import_key(
    ctx: typer.Context,
    name: str,
    key_file: Annotated[Path, typer.Option()],
    password_file: PasswordFile = None,
) -> None:
    """Move an existing Ed25519 key into the encrypted vault."""
    password = password_for(ctx, password_file, confirm=True)
    save_account(
        ctx,
        seal_account(name, "private_key", secret_file(key_file, "private-key").strip(), password),
    )


@accounts.command()
def derive(
    ctx: typer.Context,
    source: str,
    name: str,
    index: Annotated[int, typer.Option(min=0, max=2**32 - 1)],
    password_file: PasswordFile = None,
) -> None:
    """Add another account from the same recovery phrase."""
    original = ctx.obj.store.read("account", source, AccountBackup)
    if original.account.kind != "mnemonic":
        raise WalletError("mnemonic_required", "Choose an account backed by a recovery phrase.")
    password = password_for(ctx, password_file)
    save_account(
        ctx, seal_account(name, "mnemonic", original.secret_text(password), password, index=index)
    )


@accounts.command()
def watch(ctx: typer.Context, name: str, address: str) -> None:
    """Add a public address without a signing key."""
    save_account(
        ctx, AccountBackup(account=Account(name=name, address=address.lower(), kind="watch"))
    )


@accounts.command("list")
def list_accounts(ctx: typer.Context) -> None:
    """List local account names and public addresses."""
    rows = ctx.obj.store.entries("account", AccountBackup)
    ctx.obj.emit({"accounts": [entry.account.model_dump() for entry in rows]})


@accounts.command()
def rename(
    ctx: typer.Context, name: str, new_name: str, password_file: PasswordFile = None
) -> None:
    """Give an account another name on this device. Its grants go with it."""
    entry = ctx.obj.store.read("account", name, AccountBackup)
    account = Account.model_validate({**entry.account.model_dump(), "name": new_name})
    if account.kind == "watch":
        renamed = AccountBackup(account=account)
    else:
        # The name is sealed together with the secret, so the account is sealed again.
        password = password_for(ctx, password_file)
        secret = entry.secret_text(password)
        renamed = seal_account(new_name, account.kind, secret, password, index=account.index)
    replace_account(ctx.obj.store, entry, renamed)
    ctx.obj.emit(renamed.account.model_dump())


@accounts.command()
def remove(
    ctx: typer.Context,
    name: str,
    backup: Annotated[
        Path | None, typer.Option(help="Backup file of this account. It is tested first.")
    ] = None,
    password_file: Annotated[
        Path | None, typer.Option(help="Owner-only file with the password of the backup.")
    ] = None,
    without_backup: Annotated[
        str | None,
        typer.Option(metavar="ADDRESS", help="Lose the account for good: its full address."),
    ] = None,
) -> None:
    """Remove an account and its grants from this device, after testing its backup."""
    entry = ctx.obj.store.read("account", name, AccountBackup)
    if entry.account.kind != "watch":
        require_copy(ctx, entry.account, backup, password_file, without_backup)
    replace_account(ctx.obj.store, entry, None)
    ctx.obj.emit({"removed": name, "address": entry.account.address})


def require_copy(ctx, account: Account, backup, password_file, without_backup) -> None:
    if (backup is None) == (without_backup is None):
        if backup is not None:
            raise WalletError("invalid_options", "Choose either --backup or --without-backup.")
        raise WalletError(
            "backup_required",
            "This device may hold the only copy of the account. Test your backup with "
            "--backup FILE. To lose the account for good, repeat the command with "
            "--without-backup and its full address.",
        )
    if backup is None:
        if without_backup != account.address:
            raise WalletError("wrong_address", "This is not the full address of the account.")
        return
    copy = load_document(backup, AccountBackup)
    if copy.account.address != account.address:
        raise WalletError("wrong_backup", "This is the backup of another account.")
    copy.unlock(password_for(ctx, password_file, wallet="Backup"))


@accounts.command()
def backup(
    ctx: typer.Context,
    out: Annotated[Path, typer.Option()],
    name: Annotated[str | None, typer.Argument()] = None,
    private_wallet: Annotated[
        Path | None, typer.Option(help="Copy this encrypted private XIAN wallet.")
    ] = None,
) -> None:
    """Back up a signing account or a private XIAN wallet."""
    if private_wallet is not None:
        if name is not None:
            raise WalletError("invalid_options", "Choose a public account or a private wallet.")
        from .private_cli import backup as private_backup

        return private_backup(ctx, private_wallet, out)
    if name is None:
        raise WalletError("invalid_options", "Enter an account name or --private-wallet.")
    entry = ctx.obj.store.read("account", name, AccountBackup)
    write_new(out, entry.model_dump_json(indent=2) + "\n")
    ctx.obj.emit({"account": name, "backup_file": str(out)})


@accounts.command()
def restore_backup(
    ctx: typer.Context,
    backup_file: Path,
    password_file: PasswordFile = None,
    private_out: Annotated[
        Path | None, typer.Option(help="Restore a private XIAN backup to this new file.")
    ] = None,
) -> None:
    """Restore a signing account or an encrypted private XIAN wallet."""
    if private_out is not None:
        from .shielded import restore as private_restore

        return private_restore(ctx, backup_file, private_out, password_file)
    entry = load_document(backup_file, AccountBackup)
    if entry.account.kind != "watch":
        entry.unlock(password_for(ctx, password_file))
    save_account(ctx, entry)


@accounts.command()
def export_recovery(
    ctx: typer.Context,
    name: str,
    out: Annotated[Path, typer.Option()],
    password_file: PasswordFile = None,
) -> None:
    """Write the mnemonic to an owner-only file for offline recovery."""
    entry = ctx.obj.store.read("account", name, AccountBackup)
    if entry.account.kind != "mnemonic":
        raise WalletError("mnemonic_required", "Choose an account backed by a recovery phrase.")
    write_new(out, entry.secret_text(password_for(ctx, password_file)) + "\n")
    ctx.obj.emit({"account": name, "recovery_file": str(out)})


def receive(
    ctx: typer.Context,
    name: Annotated[str | None, typer.Argument()] = None,
    qr: bool = False,
    private_wallet: Annotated[
        Path | None, typer.Option(help="Issue a one-time invoice from this private XIAN wallet.")
    ] = None,
    out: Annotated[
        Path | None, typer.Option(help="Save the private invoice for the sender.")
    ] = None,
    password_file: PasswordFile = None,
) -> None:
    """Check a public address on the selected network or share a private invoice file."""
    if private_wallet is not None:
        if name is not None or qr or out is None:
            raise WalletError(
                "invalid_options", "Use --private-wallet WALLET --out INVOICE for private receipt."
            )
        from .shielded import invoice

        return invoice(ctx, private_wallet, out, password_file)
    if name is None or out is not None or password_file is not None:
        raise WalletError(
            "invalid_options", "Enter an account name or --private-wallet WALLET --out INVOICE."
        )
    receive_public(ctx, name, qr)


def receive_public(ctx: typer.Context, name: str, qr: bool) -> None:
    entry = ctx.obj.store.read("account", name, AccountBackup)
    asyncio.run(check_receive_address(ctx.obj.store, ctx.obj.node(), entry.account.address))
    ctx.obj.emit(entry.account.model_dump())
    if qr and not ctx.obj.as_json:
        Console().print(address_qr(entry.account.address), markup=False, highlight=False)


@accounts.command("create-hybrid")
def create_hybrid(
    ctx: typer.Context,
    chain_id: Annotated[str, typer.Option(help="Exact chain ID for the new account.")],
    transition_chi: Annotated[int, typer.Option(min=1, max=2**53 - 1)],
    out: Annotated[
        Path, typer.Option(help="New owner-only directory for custody and registration.")
    ],
    password_file: PasswordFile = None,
) -> None:
    """Prepare a native hybrid account and its exact signed registration offline."""
    hybrid_sdk()
    from xian_py.account_master import MasterAccountTransitionDraft

    from .hybrid_transitions import publish_draft

    password = password_for(ctx, password_file, confirm=True)
    draft = MasterAccountTransitionDraft.create(chain_id)
    ctx.obj.emit(
        publish_draft(draft, password, out, operation="create", nonce=0, chi=transition_chi)
    )


@accounts.command("export-authority")
def export_authority(ctx: typer.Context, sender: str, out: Annotated[Path, typer.Option()]) -> None:
    """Export the committed authority from your verifying RPC for offline approval."""
    from pydantic import TypeAdapter

    from .chain import current_authority
    from .domain import Address

    sender = TypeAdapter(Address).validate_python(sender)

    async def selected_record():
        node = ctx.obj.node()
        return await current_authority(node, await node.identity(), sender)

    authority = asyncio.run(selected_record())
    if authority is None:
        raise WalletError("missing_authority", "The sender is not registered for hybrid spending.")
    remember_current(ctx, authority)
    write_new(out, authority.model_dump_json() + "\n")
    ctx.obj.emit({"address": sender, "authority_file": str(out)})


@accounts.command("submit-transition", help="Verify and relay a signed key rotation or recovery.")
@accounts.command("register", help="Verify and relay a signed native account creation.")
def submit_account_operation(
    ctx: typer.Context,
    signed_file: Path,
    address: Annotated[str, typer.Option()],
    wait: Annotated[float, typer.Option(min=0.1, max=120)] = 12,
) -> None:
    from .hybrid_transitions import relay_transition

    ctx.obj.finality(
        asyncio.run(
            relay_transition(
                ctx.obj.node(), signed_file, address, wait, creation=ctx.info_name == "register"
            )
        )
    )


def remember_current(ctx, trusted: AccountAuthority) -> None:
    with ctx.obj.store.transaction(write=True) as db:
        remember_authority(db, trusted.network, trusted.sender, trusted)


@accounts.command("restore-active")
def restore_active(
    ctx: typer.Context,
    master: Annotated[Path, typer.Option()],
    authority: Annotated[Path, typer.Option()],
    out: Annotated[Path, typer.Option()],
    password_file: PasswordFile = None,
):
    """Recover an encrypted active backup from the offline master and current public record."""
    from .hybrid_transitions import credential

    sdk = hybrid_sdk()
    password = password_for(ctx, password_file)
    current = load_document(authority, AccountAuthority)
    backup = credential(master, password, "active", current, master=True)
    remember_current(ctx, current)
    wallet = sdk.HybridWallet(backup).with_committed_policy(current.policy, current.record)
    encrypted = wallet.export_active_backup(password)
    if sdk.decrypt_backup(encrypted, password)["record"] != current.record:
        raise WalletError(
            "backup_mismatch", "Restored backup did not reopen to the current record."
        )
    write_new(out, encrypted)
    ctx.obj.emit({"address": current.sender, "active_backup": str(out)})


@accounts.command("change-keys")
def change_keys(
    ctx: typer.Context,
    operation: Literal["rotate", "recover"],
    credential_file: Annotated[Path, typer.Option("--credential")],
    authority: Annotated[Path, typer.Option()],
    nonce: Annotated[int, typer.Option(min=0, max=2**53 - 1)],
    out: Annotated[Path, typer.Option()],
    password_file: PasswordFile = None,
):
    """Save the next encrypted master, then authorize the key change with current recovery keys."""
    hybrid_sdk()
    from xian_py.account_master import MasterAccountTransitionDraft

    from .hybrid_transitions import credential, publish_draft

    password = password_for(ctx, password_file)
    current = load_document(authority, AccountAuthority)
    old = credential(credential_file, password, "recovery", current)
    remember_current(ctx, current)
    draft = MasterAccountTransitionDraft(
        current.network.chain_id,
        current.sender,
        current.record["epoch"] + 1,
        policy_version=current.policy["version"],
    )
    ctx.obj.emit(
        publish_draft(
            draft,
            password,
            out,
            operation=operation,
            nonce=nonce,
            chi=current.policy["transition_chi"],
            authority=old,
        )
    )
