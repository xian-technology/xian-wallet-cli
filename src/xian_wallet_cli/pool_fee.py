"""One owner-reviewed XPF1 submission, with no public account or sponsor."""

import asyncio
import base64
import hashlib
from pathlib import Path
from typing import Annotated

import typer

from .accounts_cli import PasswordFile, password_for
from .chain import current_private_fee_limit
from .chain_apps import owner_review
from .domain import NATIVE_POOL, WalletError, atom_amount, xian_value
from .files import write_new
from .matrict import execute, locked_backup, save_backup
from .matrict_history import finalized_history
from .private_exchange import InvoiceKey, box
from .shielded import ReviewOnly, encrypted_result, movement_review, movement_target

CHI = {"withdraw": 45000, "transfer": 90000}


async def price(node, network, action):
    limit = await current_private_fee_limit(node, network)
    limit.check(CHI[action])
    if await node.state(NATIVE_POOL, "private_fees_v1") is not True:
        raise WalletError("private_fee_disabled", "The selected pool does not enable private fees.")
    rate = await node.state("chi_cost", "S", "value")
    if type(rate) is not int or rate <= 0 or CHI[action] * 100_000_000 % rate:
        raise WalletError(
            "invalid_private_rate", "The fee does not have an exact whole-atom price."
        )
    if await node.identity() != network:
        raise WalletError("network_mismatch", "The selected network changed.")
    return {
        "approvedAtoms": str(CHI[action] * 100_000_000 // rate),
        "policy": {"chiRate": str(rate), "txFeeMode": "paid_metered", "maxTxChi": limit.max_tx_chi},
    }


def checked_frame(result, action, target, amount, fee):
    try:
        raw = base64.b64decode(result["privateFrame"], validate=True)
    except (TypeError, KeyError, ValueError) as exc:
        raise WalletError(
            "invalid_private_frame", "No valid fee frame from the local engine."
        ) from exc
    tx_hash = hashlib.sha256(raw).hexdigest().upper()
    pay = action == "transfer"
    debit = 12 + 97241 * pay
    dest = debit + 86719
    expected = bytes(32) if pay else bytes.fromhex(target)
    gross = int(fee) + (0 if pay else int(amount))
    if not all(
        (
            len(raw) == debit + 97742,
            raw[:12] == b"XPF1" + int(fee).to_bytes(8, "little"),
            not pay or raw[12:17] == b"XMP1\x02",
            raw[debit : debit + 5] == b"XMP1\x03",
            raw[dest : dest + 40] == expected + gross.to_bytes(8, "little"),
            tx_hash == result.get("privateFrameHash"),
        )
    ):
        raise WalletError(
            "private_fee_mismatch", "The engine output differs from the reviewed fee or withdrawal."
        )
    return raw, tx_hash


def spend(
    ctx: typer.Context,
    wallet: Path,
    amount: Annotated[str, typer.Option()],
    invoice: Annotated[Path | None, typer.Option()] = None,
    withdraw_to: Annotated[str | None, typer.Option()] = None,
    fee: Annotated[str | None, typer.Option(help="Exact fee in XIAN, required to submit.")] = None,
    receipt: Annotated[Path | None, typer.Option(help="New local transaction hash file.")] = None,
    review_only: ReviewOnly = False,
    authorize_and_submit: Annotated[bool, typer.Option("--authorize-and-submit")] = False,
    password_file: PasswordFile = None,
    invoice_key_file: InvoiceKey = None,
    invoice_fingerprint: str | None = None,
):
    """Pay an invoice or withdraw with the fee taken from private notes. Test networks only."""
    if bool(invoice) == bool(withdraw_to) or (invoice_key_file and not invoice):
        raise WalletError("destination_required", "Choose either --invoice or --withdraw-to.")
    if review_only and authorize_and_submit:
        raise WalletError("invalid_options", "Choose review or submission.")
    if not review_only and (
        receipt is None or fee is None or (ctx.obj.as_json and not authorize_and_submit)
    ):
        raise WalletError(
            "private_fee_approval",
            "Provide --receipt and --fee. JSON submission also requires --authorize-and-submit.",
        )
    action = "transfer" if invoice else "withdraw"
    target = movement_target(
        ctx,
        action,
        str(invoice) if invoice else withdraw_to,
        invoice_fingerprint,
        box(invoice_key_file) if invoice_key_file else None,
    )
    atoms = atom_amount(amount)

    async def run():
        node = ctx.obj.node()
        network = await node.identity()
        quote = await price(node, network, action)
        scope, history = await finalized_history(node, network, ctx.obj.store)
        cost = quote["approvedAtoms"]
        review = {
            **movement_review(action, atoms, target),
            "chain": network.chain_id,
            "pool_id": scope["pool_id"],
            "fee_xian": xian_value(cost),
            "fee_source": "private notes",
            "total_xian": xian_value(int(atoms) + int(cost)),
            "chi": CHI[action],
            "public": "Time, fee, operation, candidates and any public withdrawal.",
        }
        if review_only:
            return review
        if atom_amount(fee) != cost:
            raise WalletError("private_fee_mismatch", "Review the exact current private fee again.")
        owner_review(ctx, review, authorize_and_submit, "Spend these private funds and submit now?")
        password = password_for(ctx, password_file, wallet="Private wallet")
        with locked_backup(wallet) as old:
            result = execute(
                "private-fee-" + action,
                scope,
                password,
                backup=old,
                history=history,
                amount=atoms,
                recipient=target,
                privateFee=quote,
            )
            raw, digest = checked_frame(result, action, target, atoms, cost)
            if await price(node, network, action) != quote:
                raise WalletError("private_fee_changed", "The fee policy changed. Review again.")
            save_backup(wallet, encrypted_result(result), replace=True)
            write_new(receipt, digest + "\n")
            await node.broadcast_private(raw, digest)
        return {
            "tx_hash": digest,
            "status": "admitted",
            "receipt": str(receipt),
            "next": "Check finality and sync the private wallet before spending again.",
        }

    ctx.obj.emit(asyncio.run(run()))
