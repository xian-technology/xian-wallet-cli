"""Account management and the receive workflow."""

import asyncio
import sys
from pathlib import Path
from typing import Annotated, Literal

import typer
from rich.console import Console
from xian_py.exception import AccountError, XianException

from .activity import remember_authority
from .addresses import (
    find_accounts,
    found_entries,
    look,
    mark_searched,
    remember_made_here,
    same_phrase,
)
from .domain import AccountAuthority, WalletError, hybrid_sdk
from .files import load_document, write_new
from .permissions import replace_account
from .presentation import address_qr, visible
from .vault import Account, AccountBackup, new_mnemonic, seal_account, secret_file

accounts = typer.Typer(no_args_is_help=True, help="Create, restore, back up or watch accounts.")
PasswordFile = Annotated[Path | None, typer.Option(help="Owner-only password file for the signer.")]
BackupPasswordFile = Annotated[
    Path | None, typer.Option(help="Password of the backup file, if it is another one.")
]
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


def add_account(ctx: typer.Context, backup: AccountBackup) -> None:
    ctx.obj.store.add("account", backup.account.name, backup)


def show_row(ctx: typer.Context, entry: AccountBackup, **extra) -> None:
    here = asyncio.run(look(ctx.obj.store, ctx.obj.node(), [entry]))
    ctx.obj.emit({**here.row(entry), **extra})


def save_account(ctx: typer.Context, backup: AccountBackup) -> None:
    add_account(ctx, backup)
    show_row(ctx, backup)


@accounts.command()
def create(ctx: typer.Context, name: str, password_file: PasswordFile = None) -> None:
    """Create an account with a new recovery phrase. It is free and ready at once."""
    password = password_for(ctx, password_file, confirm=True)
    entry = seal_account(name, "mnemonic", new_mnemonic(), password, index=0)
    add_account(ctx, entry)
    remember_made_here(ctx.obj.store, entry.account.address)
    show_row(ctx, entry)


@accounts.command()
def restore(
    ctx: typer.Context,
    name: str,
    mnemonic_file: Annotated[Path, typer.Option(help="Owner-only BIP39 recovery phrase file.")],
    password_file: PasswordFile = None,
    index: Index = 0,
) -> None:
    """Restore an account with the address of the browser and mobile wallets."""
    password = password_for(ctx, password_file, confirm=True)
    phrase = " ".join(secret_file(mnemonic_file, "recovery phrase").split())
    entry = seal_account(name, "mnemonic", phrase, password, index=index)
    add_account(ctx, entry)
    try:
        found = search_phrase(ctx, entry, phrase, password)
    except WalletError, XianException, OSError:
        found = []  # The note of the account says how to search later.
    show_row(ctx, entry, **({"found": found} if found else {}))


def search_phrase(ctx, entry: AccountBackup, phrase: str, password: str) -> list[str]:
    """Add the other accounts of a phrase that a strict network knows. Returns their names."""
    store, node = ctx.obj.store, ctx.obj.node()
    here = asyncio.run(look(store, node, [entry]))
    if here.chain is None or not here.chain.strict or here.odd:
        return []
    numbers, olds = asyncio.run(find_accounts(node, phrase))
    existing = store.entries("account", AccountBackup)
    new = found_entries(entry, phrase, password, numbers, olds, existing)
    for item in new:
        store.add("account", item.account.name, item)
    searched = [item.account.address for item in (entry, *new)]
    asyncio.run(look(store, node, new))
    mark_searched(store, here.chain_id, searched)
    return [item.account.name for item in new]


@accounts.command()
def search(ctx: typer.Context, name: str, password_file: PasswordFile = None) -> None:
    """Find the other addresses of a recovery phrase on a network with strict accounts."""
    entry = ctx.obj.store.read("account", name, AccountBackup)
    require_phrase(entry)
    password = password_for(ctx, password_file)
    phrase = entry.secret_text(password)
    if entry.account.new_address is None:
        # An older version of the wallet made this entry. Its new address needs no network.
        index = entry.account.index
        renewed = seal_account(name, "mnemonic", phrase, password, index=index, keys=entry.keys)
        replace_account(ctx.obj.store, entry, renewed)
        entry = renewed
    else:
        asyncio.run(ctx.obj.node().identity())  # Says why nothing can be searched.
    show_row(ctx, entry, found=search_phrase(ctx, entry, phrase, password))


def require_phrase(entry: AccountBackup) -> None:
    if entry.account.kind != "mnemonic":
        raise WalletError("mnemonic_required", "Choose an account backed by a recovery phrase.")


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
    require_phrase(original)
    password = password_for(ctx, password_file)
    entry = seal_account(name, "mnemonic", original.secret_text(password), password, index=index)
    add_account(ctx, entry)
    same_phrase(ctx.obj.store, original.account.address, entry.account.address)
    show_row(ctx, entry)


@accounts.command()
def watch(ctx: typer.Context, name: str, address: str) -> None:
    """Add a public address without a signing key."""
    save_account(
        ctx, AccountBackup(account=Account(name=name, address=address.lower(), kind="watch"))
    )


@accounts.command("list")
def list_accounts(ctx: typer.Context) -> None:
    """List local account names and public addresses."""
    entries = ctx.obj.store.entries("account", AccountBackup)
    here = asyncio.run(look(ctx.obj.store, ctx.obj.node(), entries))
    ctx.obj.emit({"accounts": [here.row(entry) for entry in entries]})


@accounts.command()
def rename(
    ctx: typer.Context, name: str, new_name: str, password_file: PasswordFile = None
) -> None:
    """Give an account another name on this device. Its grants go with it."""
    entry = ctx.obj.store.read("account", name, AccountBackup)
    account = Account.model_validate({**entry.account.model_dump(), "name": new_name})
    if account.kind in ("watch", "keys"):
        renamed = AccountBackup(account=account, keys=entry.keys)
    else:
        # The name is sealed together with the secret, so the account is sealed again.
        password = password_for(ctx, password_file)
        secret = entry.secret_text(password)
        renamed = seal_account(
            new_name, account.kind, secret, password, index=account.index, keys=entry.keys
        )
    replace_account(ctx.obj.store, entry, renamed)
    show_row(ctx, renamed)


@accounts.command()
def remove(
    ctx: typer.Context,
    name: str,
    backup: Annotated[
        Path | None,
        typer.Option(help="Backup file of this account or of all. It is tested first."),
    ] = None,
    backup_password_file: BackupPasswordFile = None,
    password_file: PasswordFile = None,
    without_backup: Annotated[
        str | None,
        typer.Option(metavar="ADDRESS", help="Lose the account for good: its full address."),
    ] = None,
) -> None:
    """Remove an account and its grants from this device, after testing its backup."""
    entry = ctx.obj.store.read("account", name, AccountBackup)
    if entry.account.kind != "watch":
        require_copy(ctx, entry, backup, backup_password_file, password_file, without_backup)
    replace_account(ctx.obj.store, entry, None)
    ctx.obj.emit({"removed": name})


def require_copy(
    ctx, entry: AccountBackup, backup, backup_password_file, password_file, without_backup
) -> None:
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
        if without_backup not in entry.addresses:
            raise WalletError("wrong_address", "This is not the full address of the account.")
        return
    other = password_for(ctx, backup_password_file or password_file, wallet="Backup")
    addresses, records = opened_copy(backup, other)
    if not entry.secret_addresses <= addresses:
        raise WalletError("wrong_backup", "This is the backup of another account.")
    # Which keys an account has is sealed, so only its own password can tell old ones apart.
    if entry.keys and any(
        mine not in records for mine in entry.key_records(password_for(ctx, password_file))
    ):
        raise WalletError(
            "wrong_backup", "This backup doesn't have the current keys of the account."
        )


def opened_copy(path: Path, password: str) -> tuple[set[str], list[dict]]:
    """What a backup of any kind brings back: addresses, and separate keys."""
    from .wallet_file import is_wallet_file, open_wallet_file, read_backup_text
    from .wallet_import import account_secrets, vault_keys

    text = read_backup_text(path)
    if not is_wallet_file(text):
        copy = AccountBackup.model_validate_json(text)
        copy.check_password(password)
        return copy.secret_addresses, copy.key_records(password)
    file = open_wallet_file(text, password)
    keys = vault_keys(file)
    addresses = {address for secret in account_secrets(file, keys) for address in secret.addresses}
    return addresses, [item["record"] for group in keys.values() for item in group.every]


@accounts.command()
def backup(
    ctx: typer.Context,
    out: Annotated[Path, typer.Option()],
    name: Annotated[str | None, typer.Argument()] = None,
    private_wallet: Annotated[
        Path | None, typer.Option(help="Copy this encrypted private XIAN wallet.")
    ] = None,
    all_accounts: Annotated[
        bool,
        typer.Option("--all", help="All accounts, in a file that every Xian wallet opens."),
    ] = False,
    without: Annotated[
        list[str] | None, typer.Option(help="With --all: leave out this account.")
    ] = None,
    backup_password_file: BackupPasswordFile = None,
    password_file: PasswordFile = None,
) -> None:
    """Back up one account, all of them, or a private XIAN wallet."""
    if [name is not None, private_wallet is not None, all_accounts].count(True) != 1:
        raise WalletError("invalid_options", "Enter an account name, --all or --private-wallet.")
    if all_accounts:
        return backup_wallet(ctx, out, without or [], backup_password_file, password_file)
    if without or backup_password_file or password_file:
        raise WalletError(
            "invalid_options",
            "--without and the password files belong to --all. Other files keep their password.",
        )
    if private_wallet is not None:
        from .private_cli import backup as private_backup

        return private_backup(ctx, private_wallet, out)
    entry = ctx.obj.store.read("account", name, AccountBackup)
    write_new(out, entry.model_dump_json(indent=2) + "\n")
    ctx.obj.emit({"account": name, "backup_file": str(out)})


def two_passwords(ctx, password_file, backup_password_file, *, new_file: bool) -> tuple[str, str]:
    """The passwords of the vault and of a file. In headless mode one may stand for both."""
    password = password_for(ctx, password_file, confirm=not new_file)
    if backup_password_file is None and password_file is not None:
        other = password
    else:
        other = password_for(ctx, backup_password_file, confirm=new_file, wallet="Backup file")
    ctx.obj.note("This can take a few seconds for each account.")
    return password, other


def backup_wallet(ctx, out: Path, without, backup_password_file, password_file) -> None:
    from .wallet_export import wallet_payload
    from .wallet_file import open_wallet_file, seal_wallet_file

    password, other = two_passwords(ctx, password_file, backup_password_file, new_file=True)
    payload, answer = wallet_payload(ctx.obj.store, password, without)
    text = seal_wallet_file(payload, other)
    open_wallet_file(text, other)
    write_new(out, text)
    emit_notes(ctx, {"accounts": answer["accounts"], "backup_file": str(out)}, answer["notes"])


def emit_notes(ctx, data: dict, notes: list[str]) -> None:
    """The notes as lines of their own for a person."""
    ctx.obj.emit({**data, "notes": notes} if ctx.obj.as_json else data)
    for note in notes:
        ctx.obj.note(visible(note))


@accounts.command()
def restore_backup(
    ctx: typer.Context,
    backup_file: Path,
    password_file: PasswordFile = None,
    private_out: Annotated[
        Path | None, typer.Option(help="Restore a private XIAN backup to this new file.")
    ] = None,
    backup_password_file: BackupPasswordFile = None,
) -> None:
    """Restore an account, the accounts of a file of any Xian wallet, or private XIAN."""
    if private_out is not None:
        from .shielded import restore as private_restore

        return private_restore(ctx, backup_file, private_out, password_file)
    from .wallet_file import is_wallet_file, read_backup_text

    text = read_backup_text(backup_file)
    if is_wallet_file(text):
        return restore_wallet(ctx, text, password_file, backup_password_file)
    entry = load_document(backup_file, AccountBackup)
    if entry.account.kind != "watch":
        entry.check_password(password_for(ctx, backup_password_file or password_file))
    save_account(ctx, entry)


def restore_wallet(ctx, text: str, password_file, backup_password_file) -> None:
    from .wallet_file import open_wallet_file
    from .wallet_import import apply_import, plan_import

    password, other = two_passwords(ctx, password_file, backup_password_file, new_file=False)
    store, node = ctx.obj.store, ctx.obj.node()
    plan = plan_import(store, node, open_wallet_file(text, other), password)
    apply_import(store, plan)
    here = asyncio.run(look(store, node, plan.new))
    emit_notes(
        ctx,
        {
            "accounts": [here.row(entry) for entry in plan.new],
            "already_here": plan.here,
            "new_keys": [new.account.name for _old, new in plan.renewed],
            "networks": [profile.name for profile in plan.networks],
            "tokens": [token.name for token in plan.tokens],
        },
        plan.notes,
    )


@accounts.command()
def export_recovery(
    ctx: typer.Context,
    name: str,
    out: Annotated[Path, typer.Option()],
    password_file: PasswordFile = None,
) -> None:
    """Write the mnemonic to an owner-only file for offline recovery."""
    entry = ctx.obj.store.read("account", name, AccountBackup)
    require_phrase(entry)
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
    here = asyncio.run(look(ctx.obj.store, ctx.obj.node(), [entry]))
    row = here.row(entry)
    if row["address"] is None:
        raise here.missing(entry)
    ctx.obj.emit(row)
    if qr and not ctx.obj.as_json:
        Console().print(address_qr(row["address"]), markup=False, highlight=False)


@accounts.command("export-authority")
def export_authority(ctx: typer.Context, sender: str, out: Annotated[Path, typer.Option()]) -> None:
    """Export the committed authority from your verifying RPC for offline approval."""
    from .chain import current_authority
    from .profiles import resolve_address

    sender = resolve_address(ctx, sender)

    async def selected_record():
        node = ctx.obj.node()
        return await current_authority(node, await node.identity(), sender)

    authority = asyncio.run(selected_record())
    if authority is None:
        raise WalletError("missing_authority", "This network does not have keys of the sender.")
    require_record(authority)
    remember_current(ctx, authority)
    write_new(out, authority.model_dump_json() + "\n")
    ctx.obj.emit({"address": sender, "authority_file": str(out)})


def require_record(authority: AccountAuthority) -> None:
    if authority.record is None:
        raise WalletError("first_transaction_needed", str(AccountError("first_transaction_needed")))


@accounts.command("submit-transition")
def submit_account_operation(
    ctx: typer.Context,
    signed_file: Path,
    address: Annotated[str, typer.Option()],
    wait: Annotated[float, typer.Option(min=0.1, max=120)] = 12,
) -> None:
    """Verify and relay a signed key rotation or recovery."""
    from .hybrid_transitions import relay_transition

    ctx.obj.finality(asyncio.run(relay_transition(ctx.obj.node(), signed_file, address, wait)))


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
    require_record(current)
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
    authority: Annotated[Path, typer.Option()],
    nonce: Annotated[int, typer.Option(min=0, max=2**53 - 1)],
    out: Annotated[Path, typer.Option()],
    credential_file: Annotated[
        Path | None, typer.Option("--credential", help="Current master or recovery backup.")
    ] = None,
    account: Annotated[
        str | None, typer.Option(help="Account whose recovery phrase made the current keys.")
    ] = None,
    password_file: PasswordFile = None,
):
    """Save the next encrypted master, then authorize the key change with current recovery keys."""
    hybrid_sdk()
    from xian_py.account_master import MasterAccountTransitionDraft

    from .hybrid_transitions import credential, phrase_recovery, publish_draft

    if (account is None) == (credential_file is None):
        raise WalletError("invalid_options", "Choose either --credential or --account.")
    password = password_for(ctx, password_file)
    current = load_document(authority, AccountAuthority)
    require_record(current)
    if account is None:
        old = credential(credential_file, password, "recovery", current)
    else:
        entry = ctx.obj.store.read("account", account, AccountBackup)
        old = phrase_recovery(entry, password, current)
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
