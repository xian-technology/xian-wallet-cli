"""Owner-local private XIAN and isolated historical note recovery."""

import asyncio
import re
from pathlib import Path
from typing import Annotated, Literal

import typer

from .accounts_cli import PasswordFile, password_for
from .chain import prepare_call
from .chain_apps import owner_review, save_proposal
from .domain import NATIVE_POOL, WalletError, exact_call_kwargs, native_pool_call
from .files import write_new
from .matrict import execute, inspect_record, locked_backup, save_backup
from .matrict_history import finalized_history, pool_scope
from .profiles import resolve_address
from .shielded_archive import archive

shielded = typer.Typer(no_args_is_help=True, help="Manage private XIAN on the selected network.")
shielded.add_typer(archive, name="archive")
Out = Annotated[Path, typer.Option(help="Write a new file without replacing an existing one.")]
Atoms = Annotated[str, typer.Option(help="Integer XIAN atoms. 100,000,000 atoms equal one XIAN.")]
MAX_NOTE_ATOMS = 2**63 - 1


async def active_scope(node):
    return pool_scope(await node.matrict_page("/matrict/status"), await node.identity())


def encrypted_result(reply):
    backup = reply.get("backup")
    if (
        not isinstance(backup, dict)
        or set(backup) != {"format", "salt", "nonce", "ciphertext"}
        or backup.get("format") != "xian-matrict-wallet-v1"
        or not all(
            isinstance(backup[k], str) and backup[k] for k in ("salt", "nonce", "ciphertext")
        )
    ):
        raise WalletError(
            "invalid_backup", "The local engine returned no recognized encrypted backup."
        )
    return backup


def public_invoice(path):
    with path.open("rb") as f:
        data = f.read(32_769)
    if len(data) > 32_768:
        raise WalletError("invalid_invoice", "The native XIAN invoice is too large.")
    try:
        invoice = data.rstrip(b"\r\n").decode("ascii")
    except UnicodeError as exc:
        raise WalletError("invalid_invoice", "Invalid native XIAN invoice.") from exc
    if not invoice.startswith("xmi1:") or any(c.isspace() for c in invoice):
        raise WalletError("invalid_invoice", "Expected a one-time xmi1 invoice.")
    return invoice


@shielded.command()
def create(ctx: typer.Context, out: Out, password_file: PasswordFile = None):
    """Create an encrypted wallet for the selected chain and native pool."""
    password = password_for(ctx, password_file, confirm=True)
    if len(password) < 12:
        raise WalletError("weak_password", "Use a vault password of at least 12 characters.")
    scope = asyncio.run(active_scope(ctx.obj.node()))
    save_backup(out, encrypted_result(execute("create", scope, password)), replace=False)
    ctx.obj.emit({"backup_file": str(out), "scope": scope})


@shielded.command()
def restore(ctx: typer.Context, backup: Path, out: Out, password_file: PasswordFile = None):
    """Check an encrypted backup against the selected pool and save an independent copy."""
    scope = asyncio.run(active_scope(ctx.obj.node()))
    with locked_backup(backup) as old:
        reply = execute("restore", scope, password_for(ctx, password_file), backup=old)
        save_backup(out, encrypted_result(reply), replace=False)
    ctx.obj.emit({"backup_file": str(out), "scope": scope, "sync_required": True})


@shielded.command()
def invoice(ctx: typer.Context, backup: Path, out: Out, password_file: PasswordFile = None):
    """Issue a single-use public receiving invoice."""
    scope = asyncio.run(active_scope(ctx.obj.node()))
    with locked_backup(backup) as old:
        reply = execute("invoice", scope, password_for(ctx, password_file), backup=old)
        value = reply.get("invoice")
        if not isinstance(value, str) or not value.startswith("xmi1:"):
            raise WalletError(
                "invalid_invoice", "No one-time invoice returned by the local engine."
            )
        save_backup(backup, encrypted_result(reply), replace=True)
        write_new(out, value + "\n")
    ctx.obj.emit({"invoice_file": str(out), "scope": scope})


def atom_count(value, *, zero=False):
    if (
        not re.fullmatch(r"0|[1-9][0-9]{0,18}", value)
        or int(value) > MAX_NOTE_ATOMS
        or (value == "0" and not zero)
    ):
        raise WalletError(
            "invalid_amount", "Enter an integer atomic XIAN amount within the native pool range."
        )
    return int(value)


def xian_value(value):
    whole, fraction = divmod(int(value), 100_000_000)
    return f"{whole}.{fraction:08d}".rstrip("0").rstrip(".") if fraction else str(whole)


def private_balance(reply, total_notes):
    amount, count = reply.get("balance"), reply.get("note_count")
    if (
        type(count) is not int
        or not 0 <= count <= total_notes
        or not isinstance(amount, str)
        or not re.fullmatch(r"0|[1-9][0-9]{0,28}", amount)
        or int(amount) > count * MAX_NOTE_ATOMS
    ):
        raise WalletError(
            "invalid_balance", "The local engine returned an invalid private balance."
        )
    return amount, count


def scan(ctx, backup, password_file):
    password = password_for(ctx, password_file)

    async def read():
        node = ctx.obj.node()
        return await finalized_history(node, await node.identity())

    scope, history = asyncio.run(read())
    with locked_backup(backup) as old:
        reply = execute("sync", scope, password, backup=old, history=history)
        value, count = private_balance(reply, len(history["notes"]))
        save_backup(backup, encrypted_result(reply), replace=True)
    ctx.obj.emit(
        {
            "height": history["height"],
            "block_hash": history["block_hash"],
            "scope": scope,
            "balance_atoms": value,
            "balance_xian": xian_value(value),
            "note_count": count,
        }
    )


@shielded.command()
def sync(ctx: typer.Context, backup: Path, password_file: PasswordFile = None):
    """Scan all finalized notes and serials and update the encrypted backup."""
    scan(ctx, backup, password_file)


@shielded.command()
def balance(ctx: typer.Context, backup: Path, password_file: PasswordFile = None):
    """Refresh and show the private balance at a verified block."""
    scan(ctx, backup, password_file)


@shielded.command()
def allowance(
    ctx: typer.Context, sender: Annotated[str, typer.Option("--from")], amount: Atoms, out: Out
):
    """Prepare an exact public currency allowance for a deposit. Zero revokes it."""
    atom_count(amount, zero=True)

    async def draft():
        node = ctx.obj.node()
        await active_scope(node)
        return await prepare_call(
            node,
            resolve_address(ctx, sender),
            "currency",
            "approve",
            {"amount": {"__fixed__": xian_value(amount)}, "to": NATIVE_POOL},
            None,
            300,
        )

    save_proposal(ctx, asyncio.run(draft()), out)


def reviewed_kwargs(scope, call, operation, amount, target):
    if not isinstance(call, dict) or call.get("function") != operation:
        raise WalletError("unexpected_call", "The engine returned a different operation.")
    kwargs = call.get("kwargs")
    if not isinstance(kwargs, dict) or not native_pool_call(
        call.get("contract"), operation, kwargs
    ):
        raise WalletError("unexpected_call", "The engine returned a different private pool call.")
    args = exact_call_kwargs(NATIVE_POOL, operation, kwargs)
    public = inspect_record(scope, operation, args["record"])
    if operation != "pay" and public["amount_atoms"] != amount:
        raise WalletError("unexpected_call", "The public amount differs from the reviewed amount.")
    if operation == "withdraw" and public["withdraw_to"] != target:
        raise WalletError("unexpected_call", "The public withdrawal destination changed.")
    return args


@shielded.command()
def prepare(
    ctx: typer.Context,
    action: Literal["deposit", "transfer", "withdraw"],
    backup: Path,
    sender: Annotated[str, typer.Option("--from")],
    amount: Atoms,
    out: Out,
    recipient: Annotated[
        str | None, typer.Option("--to", help="Invoice file or public withdrawal account.")
    ] = None,
    password_file: PasswordFile = None,
    yes: bool = False,
):
    """Prove locally, simulate the public record, and save it for normal approval and submission."""
    atom_count(amount, zero=action == "deposit")
    if action != "deposit" and not recipient:
        raise WalletError("recipient_required", "Provide a recipient with --to.")
    address = resolve_address(ctx, sender)
    target = None
    if recipient:
        target = (
            resolve_address(ctx, recipient, "contact")
            if action == "withdraw"
            else public_invoice(Path(recipient))
        )
    password = password_for(ctx, password_file)

    async def draft():
        node = ctx.obj.node()
        network = await node.identity()
        scope, history = await finalized_history(node, network)
        owner_review(
            ctx,
            {
                "action": action,
                "amount_atoms": amount,
                "amount_xian": xian_value(amount),
                "recipient": target or "this private wallet",
                "scope": scope,
                "submitter": address,
                "height": history["height"],
            },
            yes,
            "Prepare this private XIAN movement?",
        )
        fields = {"amount": amount, "history": history}
        if target is not None:
            fields["recipient"] = target
        operation = "pay" if action == "transfer" else action
        with locked_backup(backup) as old:
            result = execute(action, scope, password, backup=old, **fields)
            args = reviewed_kwargs(scope, result.get("transaction"), operation, amount, target)
            save_backup(backup, encrypted_result(result), replace=True)
        plan = await prepare_call(
            node, address, NATIVE_POOL, operation, args, None, 300, pool_id=scope["pool_id"]
        )
        if plan.network != network:
            raise WalletError(
                "network_mismatch", "The network changed during private XIAN preparation."
            )
        return plan

    plan = asyncio.run(draft())
    write_new(out, plan.model_dump_json() + "\n")
    ctx.obj.emit(
        {
            "proposal_file": str(out),
            "proposal_id": plan.proposal_id,
            "operation": plan.function,
            "sender": address,
            "pool_id": plan.pool_id,
            "chi_limit": plan.chi_limit,
            **plan.public_record,
        }
    )
