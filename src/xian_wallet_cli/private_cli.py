"""Owner-reviewed private XIAN workflows."""

import asyncio
from decimal import Decimal
from pathlib import Path
from typing import Annotated

import typer

from . import pool_fee, shielded, sponsorship
from .accounts_cli import PasswordFile, password_for
from .activity import Activity, by_sender, refresh_activity
from .domain import NATIVE_POOL, WalletError, atom_amount, xian_value
from .files import write_new
from .matrict import ONE_PRIVATE_PIECE, execute, locked_backup, save_backup
from .private_exchange import InvoiceKey, exchange_key
from .private_fees import USUAL_CHI, read_public_xian
from .profiles import resolve_address
from .proposals import prepare_call
from .shielded import Authorize, DraftOut, Out, ReviewOnly

private = typer.Typer(
    no_args_is_help=True, help="Receive, send, deposit, withdraw, or recover private XIAN."
)
private.command("spend")(pool_fee.spend)
private.command("create")(shielded.create)
private.command("restore")(shielded.restore)
private.command("receive")(shielded.invoice)
private.command("exchange-key")(exchange_key)
private.command("request-sponsor")(sponsorship.request_sponsor)
private.command("sponsor")(sponsorship.sponsor)
Amount = Annotated[str, typer.Option(help="XIAN, up to 8 decimal places (e.g. 0.00000010).")]
Sender = Annotated[str, typer.Option("--from", help="Public account paying the transaction fee.")]
Cap = Annotated[
    int | None,
    typer.Option(
        "--chi-limit",
        min=1,
        max=2**53 - 1,
        help="Highest fee in chi. Leave it out for the usual limit of this step.",
    ),
]
Yes = Annotated[
    bool, typer.Option("--yes", help="Prepare a draft after your own review. Signing is separate.")
]


Fingerprint = Annotated[
    str | None,
    typer.Option(
        "--invoice-fingerprint",
        help="Compare the recipient's full lowercase SHA-256 digest locally.",
    ),
]


@private.command()
def backup(ctx: typer.Context, wallet: Path, out: Out):
    """Make an offline encrypted recovery copy. Keep its password separately."""
    with locked_backup(wallet) as old:
        save_backup(out, shielded.encrypted_result({"backup": old}), replace=False)
    ctx.obj.emit(
        {
            "backup_file": str(out),
            "recovery": (
                "Keep this file and its password. Restore on the same chain, "
                "then refresh your private balance."
            ),
        }
    )


@private.command()
def send(
    ctx: typer.Context,
    wallet: Path,
    sender: Sender,
    amount: Amount,
    recipient: Annotated[Path, typer.Option("--to", help="Recipient's one-time invoice file.")],
    out: DraftOut = None,
    password_file: PasswordFile = None,
    chi_limit: Cap = None,
    yes: Yes = False,
    authorize_record: Authorize = False,
    review_only: ReviewOnly = False,
    invoice_fingerprint: Fingerprint = None,
    invoice_key_file: InvoiceKey = None,
):
    """Prepare a private payment to an invoice. The fee payer is public."""
    shielded.prepare_movement(
        ctx,
        "transfer",
        wallet,
        sender,
        atom_amount(amount),
        out,
        str(recipient),
        password_file,
        yes,
        chi_limit,
        expected_fingerprint=invoice_fingerprint,
        invoice_key_file=invoice_key_file,
        authorize_record=authorize_record,
        review_only=review_only,
    )


@private.command()
def withdraw(
    ctx: typer.Context,
    wallet: Path,
    sender: Sender,
    amount: Amount,
    recipient: Annotated[
        str | None, typer.Option("--to", help="Public account. Your own one when left out.")
    ] = None,
    out: DraftOut = None,
    password_file: PasswordFile = None,
    chi_limit: Cap = None,
    yes: Yes = False,
    authorize_record: Authorize = False,
    review_only: ReviewOnly = False,
):
    """Prepare a withdrawal. The amount, destination and fee payer become public."""
    shielded.prepare_movement(
        ctx,
        "withdraw",
        wallet,
        sender,
        atom_amount(amount),
        out,
        recipient or resolve_address(ctx, sender),
        password_file,
        yes,
        chi_limit,
        authorize_record=authorize_record,
        review_only=review_only,
    )


@private.command()
def deposit(
    ctx: typer.Context,
    wallet: Path,
    sender: Sender,
    amount: Amount,
    out: DraftOut = None,
    password_file: PasswordFile = None,
    chi_limit: Cap = None,
    yes: Yes = False,
    authorize_record: Authorize = False,
    review_only: ReviewOnly = False,
):
    """Prepare the exact allowance when needed, then the deposit to your wallet."""
    atoms = atom_amount(amount)
    address = resolve_address(ctx, sender)
    node = ctx.obj.node()
    network = asyncio.run(node.identity())
    password = password_for(ctx, password_file, wallet="Private wallet")

    async def inspect_allowance():
        public = await read_public_xian(node, address)
        scope = shielded.pool_scope(await node.matrict_page("/matrict/status"), network)
        with locked_backup(wallet) as old:
            execute("restore", scope, password, backup=old)
        allowance = await node.state("currency", "approvals", address, NATIVE_POOL)
        if allowance is not None and Decimal(str(allowance)) == Decimal(amount):
            return None
        step = await prepare_call(
            node,
            ctx.obj.store,
            address,
            "currency",
            "approve",
            {"amount": {"__fixed__": xian_value(atoms)}, "to": NATIVE_POOL},
            chi_limit,
            300,
        )
        # The deposit follows its allowance: checking both at once spares the fee of the first.
        public.require(step.chi_limit + USUAL_CHI["deposit"], amount)
        return step

    shielded.require_output(out, review_only, authorize_record)
    plan = asyncio.run(inspect_allowance())
    if network != asyncio.run(node.identity()) or plan is not None and plan.network != network:
        raise WalletError("network_mismatch", "The deposit network changed during preparation.")
    if plan is None:
        return shielded.prepare_movement(
            ctx,
            "deposit",
            wallet,
            sender,
            atoms,
            out,
            None,
            password_file,
            yes,
            chi_limit,
            password=password,
            expected_network=network,
            authorize_record=authorize_record,
            review_only=review_only,
        )
    if not review_only:
        write_new(out, plan.model_dump_json() + "\n")
    ctx.obj.emit(
        {
            "operation": "allowance",
            "amount_xian": xian_value(atoms),
            "public_fee_payer": address,
            "spender": NATIVE_POOL,
            "chi_estimate": plan.chi_estimate,
            "chi_limit": plan.chi_limit,
            "proposal_file": str(out) if not review_only else None,
            "proposal_id": plan.proposal_id,
            "next": (
                "Review, approve and submit this exact public allowance. After its completed "
                "receipt, run deposit again with a new --out file. To cancel the allowance, "
                "use private revoke --from ACCOUNT --out PLAN."
            ),
        }
    )


@private.command("prepare-spending")
def prepare_spending(
    ctx: typer.Context,
    wallet: Path,
    sender: Sender,
    out: DraftOut = None,
    password_file: PasswordFile = None,
    chi_limit: Cap = None,
    yes: Yes = False,
    authorize_record: Authorize = False,
    review_only: ReviewOnly = False,
):
    """Add an empty second piece when your private XIAN is in one. A payment needs two."""
    shielded.prepare_movement(
        ctx,
        "deposit",
        wallet,
        sender,
        "0",
        out,
        None,
        password_file,
        yes,
        chi_limit,
        authorize_record=authorize_record,
        review_only=review_only,
    )


@private.command()
def revoke(ctx: typer.Context, sender: Sender, out: Out):
    """Prepare a separate public transaction setting the pool's allowance to zero."""
    return shielded.allowance(ctx, sender, "0", out)


@private.command()
def status(
    ctx: typer.Context,
    wallet: Path,
    password_file: PasswordFile = None,
    sender: Annotated[
        str | None,
        typer.Option("--from", help="Limit this device's activity to one public fee payer."),
    ] = None,
):
    """Refresh your private balance and reconcile this device's transaction receipts."""
    network, details = shielded.scan_data(ctx, wallet, password_file)
    node = ctx.obj.node()
    payer = resolve_address(ctx, sender) if sender else None

    async def recent():
        if network != await node.identity():
            raise WalletError(
                "network_mismatch", "The selected network changed while reading activity."
            )
        await refresh_activity(node, ctx.obj.store, {payer} if payer else None)
        if network != await node.identity():
            raise WalletError(
                "network_mismatch", "The selected network changed while reading receipts."
            )
        return private_activity(ctx.obj.store, network, {payer} if payer else None)

    history = asyncio.run(recent())
    help_text = "For a pending payment, check receipt HASH before sending again."
    if ctx.obj.as_json:
        ctx.obj.emit({**details, "device_activity": history, "receipt_help": help_text})
        return
    typer.echo(f"Private balance  {details['balance_xian']} XIAN")
    if hint := spending_hint(details):
        typer.echo(hint)
    typer.echo(f"Verified block   {details['height']} on {network.chain_id}")
    show_device_activity(history)
    if any(row["status"] in ("approved", "pending", "rejected") for row in history):
        typer.echo(help_text)


def spending_hint(details) -> str | None:
    if details["spendable_xian"] == details["balance_xian"]:
        return None
    if details["spendable_xian"] == "0":
        return ONE_PRIVATE_PIECE
    return f"One payment can move up to {details['spendable_xian']} XIAN."


def show_device_activity(history):
    states = {
        "approved": "Signed locally",
        "pending": "Waiting for a receipt",
        "rejected": "Admission rejected",
        "failed": "Finalized failure",
        "completed": "Finalized",
    }
    typer.echo("Recent private XIAN transactions on this device")
    if not history:
        typer.echo("No locally tracked transactions on this network.")
    for row in history:
        typer.echo(f"{states[row['status']]} · {row['operation']} · {row['tx_hash']}")
        typer.echo(f"  Public fee payer  {row['public_fee_payer']}")


def private_activity(store, network, payers):
    rows = sorted(store.entries("activity", Activity), key=lambda row: row.timestamp, reverse=True)
    history = [
        {
            "operation": row.private_operation or row.function,
            "status": row.status,
            "public_fee_payer": row.sender,
            "tx_hash": row.tx_hash,
            "height": row.height,
            "chi_used": row.chi_used,
        }
        for row in rows
        if row.network == network
        and by_sender(row, payers)
        and (row.contract == NATIVE_POOL or row.private_operation == "allowance")
    ]
    return [
        row
        for index, row in enumerate(history)
        if index < 25 or row["status"] in ("approved", "pending")
    ]


WORKFLOWS = {
    "status": "Balance and recent payments",
    "receive": "Receive with a one-time invoice",
    "send": "Send to a private invoice",
    "deposit": "Deposit public XIAN",
    "withdraw": "Withdraw to a public account",
    "prepare-spending": "Prepare a single private piece for spending",
    "revoke": "Revoke a deposit allowance",
    "backup": "Back up private wallet",
    "restore": "Restore from encrypted backup",
    "create": "Create private wallet",
}


def interactive(ctx, action):
    """Continue the selected dashboard task in the owner's terminal."""
    typer.echo(f"Private XIAN  /  {WORKFLOWS[action]}")
    if action == "create":
        typer.echo("Keep your encrypted wallet file and password to recover private XIAN.")
        return shielded.create(ctx, Path(typer.prompt("New private wallet file")))
    if action == "revoke":
        return revoke(
            ctx,
            typer.prompt("Public funding account"),
            Path(typer.prompt("New allowance proposal file")),
        )
    wallet = Path(
        typer.prompt("Encrypted backup file" if action == "restore" else "Private wallet file")
    )
    if action == "status":
        return status(ctx, wallet)
    if action in ("backup", "restore", "receive"):
        label = {
            "backup": "New recovery copy",
            "restore": "New restored wallet file",
            "receive": "Invoice file to share",
        }[action]
        handler = {"backup": backup, "restore": shielded.restore, "receive": shielded.invoice}[
            action
        ]
        return handler(ctx, wallet, Path(typer.prompt(label)))
    sender = typer.prompt("Public fee-paying account")
    if action == "prepare-spending":
        return prepare_spending(
            ctx, wallet, sender, Path(typer.prompt("New owner-only proposal file"))
        )
    amount = typer.prompt("Amount in XIAN")
    target = None
    if action == "send":
        target = Path(typer.prompt("Recipient's one-time invoice file"))
    elif action == "withdraw":
        target = typer.prompt("Public withdrawal destination", default=resolve_address(ctx, sender))
    out = Path(typer.prompt("New owner-only proposal file"))
    if action == "deposit":
        return deposit(ctx, wallet, sender, amount, out)
    handler = send if action == "send" else withdraw
    return handler(ctx, wallet, sender, amount, target, out)
