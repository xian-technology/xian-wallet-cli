"""Owner-local private XIAN."""

import asyncio
import hashlib
import re
from pathlib import Path
from typing import Annotated, Literal

import typer

from .accounts_cli import PasswordFile, password_for
from .chain import current_private_fee_limit, prepare_call
from .chain_apps import owner_review, save_proposal
from .domain import (
    MAX_NOTE_ATOMS,
    NATIVE_POOL,
    WalletError,
    exact_call_kwargs,
    native_pool_call,
    require_private_cap,
)
from .files import write_new
from .matrict import execute, inspect_record, locked_backup, save_backup
from .matrict_history import finalized_history, pool_scope
from .profiles import resolve_address

shielded = typer.Typer(no_args_is_help=True, help="Manage private XIAN on the selected network.")
Out = Annotated[Path, typer.Option(help="Write a new file without replacing an existing one.")]
Atoms = Annotated[str, typer.Option(help="Integer XIAN atoms. 100,000,000 atoms equal one XIAN.")]
DraftOut = Annotated[
    Path | None, typer.Option("--out", help="New owner-only file containing the relayable record.")
]
Authorize = Annotated[
    bool,
    typer.Option(
        "--authorize-record",
        help="Authorize creation of a relayable record. Keep the output on the owner's machine.",
    ),
]
ReviewOnly = Annotated[
    bool,
    typer.Option("--review-only", help="Show local intent without creating a relayable record."),
]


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


def invoice_fingerprint(invoice):
    return hashlib.sha256(invoice.encode("ascii")).hexdigest()


def public_invoice(path):
    try:
        with path.open("rb") as f:
            data = f.read(32_769)
    except (ValueError, OSError) as exc:
        raise WalletError(
            "invalid_invoice", "Choose a readable one-time private invoice file."
        ) from exc
    if len(data) > 32_768:
        raise WalletError("invalid_invoice", "The native XIAN invoice is too large.")
    # The v1 invoice frame contains 9,648 bytes (no Base64 padding).
    # Read a single LF/CRLF-delimited file without changing the hashed invoice.
    if not re.fullmatch(rb"xmi1:[A-Za-z0-9+/]{12864}(?:\r?\n)?", data):
        raise WalletError("invalid_invoice", "Choose a complete one-time XIAN invoice file.")
    return data.removesuffix(b"\n").removesuffix(b"\r").decode("ascii")


@shielded.command()
def create(ctx: typer.Context, out: Out, password_file: PasswordFile = None):
    """Create an encrypted wallet for the selected chain and native pool."""
    password = password_for(ctx, password_file, confirm=True)
    if len(password) < 12:
        raise WalletError("weak_password", "Use a vault password of at least 12 characters.")
    scope = asyncio.run(active_scope(ctx.obj.node()))
    save_backup(out, encrypted_result(execute("create", scope, password)), replace=False)
    ctx.obj.emit({"backup_file": str(out), "scope": scope})
    if not ctx.obj.as_json:
        typer.echo("Keep an offline copy and its password. A public account backup is separate.")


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
    if not ctx.obj.as_json:
        typer.echo(f"Invoice fingerprint  {invoice_fingerprint(value)}")
        typer.echo("Share this one-time invoice file with the payer. Keep your wallet file local.")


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


def scan_data(ctx, backup, password_file):
    password = password_for(ctx, password_file)

    async def read():
        node = ctx.obj.node()
        network = await node.identity()
        return network, await finalized_history(node, network)

    network, (scope, history) = asyncio.run(read())
    with locked_backup(backup) as old:
        reply = execute("sync", scope, password, backup=old, history=history)
        value, count = private_balance(reply, len(history["notes"]))
        save_backup(backup, encrypted_result(reply), replace=True)
    return network, {
        "height": history["height"],
        "block_hash": history["block_hash"],
        "scope": scope,
        "balance_atoms": value,
        "balance_xian": xian_value(value),
        "note_count": count,
    }


@shielded.command()
def sync(ctx: typer.Context, backup: Path, password_file: PasswordFile = None):
    """Scan all finalized notes and serials and update the encrypted backup."""
    ctx.obj.emit(scan_data(ctx, backup, password_file)[1])


@shielded.command()
def balance(ctx: typer.Context, backup: Path, password_file: PasswordFile = None):
    """Refresh and show the private balance at a verified block."""
    ctx.obj.emit(scan_data(ctx, backup, password_file)[1])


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
    out: DraftOut = None,
    recipient: Annotated[
        str | None, typer.Option("--to", help="Invoice file or public withdrawal account.")
    ] = None,
    password_file: PasswordFile = None,
    yes: bool = False,
    authorize_record: Authorize = False,
    review_only: ReviewOnly = False,
    chi_limit: Annotated[int | None, typer.Option(min=1, max=2**53 - 1)] = None,
):
    """Prove locally using --chi-limit and keep the draft on the owner's machine."""
    prepare_movement(
        ctx,
        action,
        backup,
        sender,
        amount,
        out,
        recipient,
        password_file,
        yes,
        chi_limit,
        authorize_record=authorize_record,
        review_only=review_only,
    )


def prepare_movement(
    ctx,
    action,
    backup,
    sender,
    amount,
    out,
    recipient,
    password_file,
    yes,
    chi_limit,
    *,
    password=None,
    expected_network=None,
    expected_fingerprint=None,
    authorize_record=False,
    review_only=False,
):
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
    if expected_fingerprint is not None and (
        action != "transfer" or not target or invoice_fingerprint(target) != expected_fingerprint
    ):
        raise WalletError("invoice_mismatch", "The invoice differs from the recipient fingerprint.")
    require_private_cap(chi_limit)
    if review_only and authorize_record:
        raise WalletError("invalid_options", "Choose review-only or authorize-record.")
    if not review_only and out is None:
        raise WalletError("invalid_options", "Choose an owner-only output using --out.")
    if not review_only and not authorize_record and (yes or ctx.obj.as_json):
        raise WalletError(
            "record_authorization_required",
            "Use --review-only first. Creating an independently relayable record requires "
            "--authorize-record. Keep the resulting file on the owner's machine.",
        )

    async def draft():
        node = ctx.obj.node()
        network = await node.identity()
        if expected_network is not None and network != expected_network:
            raise WalletError(
                "network_mismatch", "The deposit allowance belongs to another network."
            )
        (await current_private_fee_limit(node, network)).check(chi_limit)
        scope, history = await finalized_history(node, network)
        invoice = target if target and action != "withdraw" else None
        review = {
            "movement": {
                "transfer": "Private payment",
                "withdraw": "Withdrawal to a public account",
                "deposit": "Public deposit to private XIAN",
            }[action],
            "amount": f"{xian_value(amount)} XIAN",
            "destination": "One-time private invoice"
            if invoice
            else target or "This private wallet",
            "invoice_fingerprint": invoice_fingerprint(invoice) if invoice else None,
            "public_fee_payer": address,
            "network": network.chain_id,
            "pool_id": scope["pool_id"],
            "verified_block": history["height"],
            "fee_ceiling": f"{chi_limit} chi (local limit)",
            "visible_on_chain": {
                "deposit": "Deposit amount, funding account and fee",
                "transfer": "Fee payer, fee and pool call",
                "withdraw": "Withdrawal amount, destination, fee payer and fee",
            }[action],
            "record_authority": (
                "Anyone holding the created file can fund and enroll these deposit outputs."
                if action == "deposit"
                else "Anyone holding this file can execute the payment with another fee payer."
            ),
        }
        if review_only:
            ctx.obj.emit({**review, "record_created": False})
            return None
        owner_review(
            ctx,
            review,
            authorize_record,
            "Authorize this movement and create its relayable file on this device?",
        )
        local_password = password if password is not None else password_for(ctx, password_file)
        fields = {"amount": amount, "history": history}
        if target is not None:
            fields["recipient"] = target
        operation = "pay" if action == "transfer" else action
        with locked_backup(backup) as old:
            (await current_private_fee_limit(node, network)).check(chi_limit)
            result = execute(action, scope, local_password, backup=old, **fields)
            args = reviewed_kwargs(scope, result.get("transaction"), operation, amount, target)
            plan = await prepare_call(
                node,
                address,
                NATIVE_POOL,
                operation,
                args,
                chi_limit,
                300,
                pool_id=scope["pool_id"],
            )
            if plan.network != network:
                raise WalletError(
                    "network_mismatch", "The network changed during private XIAN preparation."
                )
            save_backup(backup, encrypted_result(result), replace=True)
        return plan

    plan = asyncio.run(draft())
    if plan is None:
        return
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
    if not ctx.obj.as_json:
        typer.echo(
            "Keep this relayable proposal file local. Review, approve and submit on this device."
        )
