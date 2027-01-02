"""One owner-reviewed private fee submission, with no public account or sponsor."""

import asyncio
import base64
import hashlib
import json
from pathlib import Path
from typing import Annotated

import typer

from .accounts_cli import PasswordFile, password_for
from .chain import current_private_fee_limit
from .chain_apps import owner_review
from .domain import NATIVE_POOL, WalletError, atom_amount, xian_value
from .files import write_new
from .matrict import execute, locked_backup, save_backup
from .matrict_history import finalized_checkpoint, finalized_history
from .private_exchange import InvoiceKey, box
from .shielded import ReviewOnly, encrypted_result, movement_review, movement_target

CHI = {"withdraw": 45000, "transfer": 90000, "single": 45000}


async def price(node, network, action):
    limit = await current_private_fee_limit(node, network)
    # Finish the same reads before any mode-dependent refusal, including on legacy pools.
    fees = await node.state(NATIVE_POOL, "private_fees_v1")
    single = await node.state(NATIVE_POOL, "single_proof_fees_v2")
    rate = await node.state("chi_cost", "S", "value")
    if await node.identity() != network:
        raise WalletError("network_mismatch", "The selected network changed.")
    limit.check(CHI[action])
    if fees is not True:
        raise WalletError("private_fee_disabled", "The selected pool does not enable private fees.")
    if action == "single" and single is not True:
        raise WalletError("private_fee_disabled", "Single-proof fees are disabled on this pool.")
    if type(rate) is not int or rate <= 0 or CHI[action] * 100_000_000 % rate:
        raise WalletError(
            "invalid_private_rate", "The fee does not have an exact whole-atom price."
        )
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
    if action == "single":
        matches = (
            len(raw) == 97253
            and raw[:12] == b"XPF2" + int(fee).to_bytes(8, "little")
            and raw[12:17] == b"XMP1\x02"
        )
    else:
        matches = _matches_redemption(raw, action, target, amount, fee)
    if not matches or tx_hash != result.get("privateFrameHash"):
        raise WalletError(
            "private_fee_mismatch", "The engine output differs from the reviewed payment."
        )
    return raw, tx_hash


def _matches_redemption(raw, action, target, amount, fee):
    pay = action == "transfer"
    debit = 12 + 97241 * pay
    dest = debit + 86719
    expected = bytes(32) if pay else bytes.fromhex(target)
    gross = int(fee) + (0 if pay else int(amount))
    return (
        len(raw) == debit + 97742
        and raw[:12] == b"XPF1" + int(fee).to_bytes(8, "little")
        and (not pay or raw[12:17] == b"XMP1\x02")
        and raw[debit : debit + 5] == b"XMP1\x03"
        and raw[dest : dest + 40] == expected + gross.to_bytes(8, "little")
    )


def _payment_mode(invoice, withdraw_to, invoice_key_file, single_proof):
    if bool(invoice) == bool(withdraw_to) or (invoice_key_file and not invoice):
        raise WalletError("destination_required", "Choose either --invoice or --withdraw-to.")
    if single_proof and not invoice:
        raise WalletError("invalid_options", "--single-proof requires an invoice.")
    action = "transfer" if invoice else "withdraw"
    return action, "single" if single_proof else action


def review_id(*, mode, network, pool_id, target, atoms, cost, backup):
    """Local comparison only. Bind the exact invoice and wallet state without publishing either."""
    intent = [
        "xian-private-spend-v1",
        network.chain_id,
        network.first_block_hash,
        pool_id,
        mode,
        CHI[mode],
        target,
        atoms,
        cost,
        backup,
    ]
    return hashlib.sha256(
        json.dumps(intent, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _check_submission(review_only, authorize_and_submit, receipt, fee, as_json, expected):
    if review_only:
        if authorize_and_submit or expected is not None:
            raise WalletError("invalid_options", "Choose review or submission.")
        return
    if authorize_and_submit and not expected:
        raise WalletError("private_fee_approval", "Provide the --review-id approved by the owner.")
    if as_json and not authorize_and_submit:
        raise WalletError(
            "private_fee_approval", "JSON submission requires --authorize-and-submit."
        )
    if None in (receipt, fee):
        raise WalletError("private_fee_approval", "Provide --receipt and --fee.")


def _confirm(ctx, review, expected, fee, cost, authorize_and_submit):
    if expected is not None and expected != review["review_id"]:
        raise WalletError(
            "private_fee_mismatch", "The private spend differs from the approved preview."
        )
    if atom_amount(fee) != cost:
        raise WalletError("private_fee_mismatch", "Review the exact current private fee again.")
    owner_review(ctx, review, authorize_and_submit, "Spend these private funds and submit now?")


def spend(
    ctx: typer.Context,
    wallet: Path,
    amount: Annotated[str, typer.Option()],
    invoice: Annotated[Path | None, typer.Option()] = None,
    withdraw_to: Annotated[str | None, typer.Option()] = None,
    fee: Annotated[str | None, typer.Option(help="Exact fee in XIAN, required to submit.")] = None,
    receipt: Annotated[Path | None, typer.Option(help="New local transaction hash file.")] = None,
    single_proof: Annotated[
        bool,
        typer.Option(
            "--single-proof", help="Experimental one-proof invoice payment. Test funds only."
        ),
    ] = False,
    review_only: ReviewOnly = False,
    authorize_and_submit: Annotated[bool, typer.Option("--authorize-and-submit")] = False,
    expected: Annotated[
        str | None,
        typer.Option(
            "--review-id", help="Owner-approved preview ID. Required for unattended submission."
        ),
    ] = None,
    password_file: PasswordFile = None,
    invoice_key_file: InvoiceKey = None,
    invoice_fingerprint: str | None = None,
):
    """Pay an invoice or withdraw with the fee taken from private notes. Test networks only."""
    action, mode = _payment_mode(invoice, withdraw_to, invoice_key_file, single_proof)
    _check_submission(review_only, authorize_and_submit, receipt, fee, ctx.obj.as_json, expected)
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
        if review_only:
            scope, _ = await finalized_checkpoint(node, network)
        else:
            scope, history = await finalized_history(node, network, ctx.obj.store)
        quote = await price(node, network, mode)
        cost = quote["approvedAtoms"]
        review = {
            **movement_review(action, atoms, target),
            "chain": network.chain_id,
            "first_block_hash": network.first_block_hash,
            "pool_id": scope["pool_id"],
            "mode": mode,
            "fee_xian": xian_value(cost),
            "fee_source": "private notes",
            "total_xian": xian_value(int(atoms) + int(cost)),
            "chi": CHI[mode],
            "proofs": 2 if mode == "transfer" else 1,
            "public": "Time, fee, operation, candidates and any public withdrawal.",
        }
        with locked_backup(wallet) as old:
            review["review_id"] = review_id(
                mode=mode,
                network=network,
                pool_id=scope["pool_id"],
                target=target,
                atoms=atoms,
                cost=cost,
                backup=old,
            )
            if review_only:
                return review
            _confirm(ctx, review, expected, fee, cost, authorize_and_submit)
            password = password_for(ctx, password_file, wallet="Private wallet")
            result = execute(
                "private-fee-" + mode,
                scope,
                password,
                backup=old,
                history=history,
                amount=atoms,
                recipient=target,
                privateFee=quote,
            )
            raw, digest = checked_frame(result, mode, target, atoms, cost)
            if await price(node, network, mode) != quote:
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
